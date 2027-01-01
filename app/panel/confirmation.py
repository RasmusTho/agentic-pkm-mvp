"""Panel confirmation service — runtime-mediated confirm/reject for Panel proposals.

The Companion UI must not write vault files directly. This module owns policy
evaluation, WriteGuard, idempotency, execution delegation, receipts, and the
typed response contract.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field, model_validator

from app.agents.panel_agent.runtime import execute_panel_intent  # noqa: F401 — patchable by tests
from app.agents.panel.writeback import (
    annotate_action_ids,
    remove_actions_from_markdown,
    stable_action_id,
    write_receipts,
)
from app.events.panel import PanelIntentEvent
from app.events.provenance import EventProvenance
from app.events.schema import make_outbox_event
from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
from app.instance.compatibility_binding import legacy_view_bindings, live_compatibility_binding_id
from app.outbox.events import INDEX_OUTBOX_PATH
from app.knowledge.contracts import WriteReceipt
from app.receipts.artifact_receipts import stamp_producing_binding
from app.services.outbox import (
    EVENT_ID_FINGERPRINT,
    append_jsonl_outbox_event,
    coerce_outbox_event,
    derive_idempotency_key,
    write_outbox_event,
)
from app.write_guard import DEFAULT_WRITE_GUARD, WriteGuard, WritesBlockedError

logger = logging.getLogger(__name__)


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)

SAME_TURN_TTL_SECONDS = 5.0
PANEL_STAGING_SCHEMA_VERSION = 1
DEFAULT_PANEL_STAGING_STATE_DIR = Path("runtime/panel")
DEFAULT_PANEL_STAGING_DB_NAME = "panel_confirmation.sqlite3"
DEFAULT_PANEL_STAGING_RETENTION_SECONDS = 7 * 24 * 60 * 60

# MVR-05B4c2: staged proposals and idempotent confirm responses are keyed by the
# vault binding that produced them. Every production stager and confirm path is a
# carrier-free compatibility write, so the default stamp is the LIVE compatibility
# binding (the registered id a scoped request for that vault presents; the sentinel
# only when no registry is bound). A carrier-free view addresses that binding, the
# legacy sentinel and unstamped (``None``: reloaded from the durable staging DB,
# which does not persist a stamp) entries. A scoped view addresses exactly its own
# binding and never the ``None`` bucket.
_DEFAULT_BINDING: Any = object()


def _resolve_stamp(binding: Any) -> str | None:
    return live_compatibility_binding_id() if binding is _DEFAULT_BINDING else binding


_ENVELOPE_KEY = "__panel_binding_envelope__"


def _wrap_durable(binding: str | None, payload_json: str) -> str:
    """Persist the producing binding inside the existing JSON column (no migration)."""

    return json.dumps({_ENVELOPE_KEY: 1, "binding_id": binding, "payload": payload_json})


def _unwrap_durable(raw: str) -> tuple[str | None, str]:
    """(binding, payload JSON). A row written before stamps existed has binding ``None``."""

    try:
        decoded = json.loads(raw)
    except ValueError:
        return None, raw
    if isinstance(decoded, dict) and decoded.get(_ENVELOPE_KEY) == 1:
        binding = decoded.get("binding_id")
        return (binding if isinstance(binding, str) and binding else None), str(
            decoded.get("payload", "")
        )
    return None, raw


def _is_legacy_binding(binding: str | None) -> bool:
    return binding in legacy_view_bindings()


def _view_bindings(binding: str | None) -> tuple[str | None, ...]:
    return legacy_view_bindings() if binding is None else (binding,)


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_panel_staging_db_path(env: dict[str, str] | None = None) -> Path:
    src = env if env is not None else os.environ
    state_dir = Path(
        src.get("PANEL_STAGING_STATE_DIR")
        or src.get("PANEL_CONFIRMATION_STATE_DIR")
        or str(DEFAULT_PANEL_STAGING_STATE_DIR)
    ).expanduser()
    return Path(
        src.get("PANEL_STAGING_DB_PATH")
        or src.get("PANEL_CONFIRMATION_DB_PATH")
        or str(state_dir / DEFAULT_PANEL_STAGING_DB_NAME)
    ).expanduser()


def _resolve_panel_staging_retention_seconds(env: dict[str, str] | None = None) -> float:
    src = env if env is not None else os.environ
    raw = src.get("PANEL_STAGING_RETENTION_SECONDS") or src.get(
        "PANEL_CONFIRMATION_RETENTION_SECONDS"
    )
    if raw is None:
        return float(DEFAULT_PANEL_STAGING_RETENTION_SECONDS)
    try:
        parsed = float(raw)
    except ValueError:
        return float(DEFAULT_PANEL_STAGING_RETENTION_SECONDS)
    return max(parsed, SAME_TURN_TTL_SECONDS)


PANEL_STAGING_DDL = [
    """
    CREATE TABLE IF NOT EXISTS panel_confirmation_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS panel_staged_proposals (
        proposal_id TEXT PRIMARY KEY,
        artifact_id TEXT NOT NULL,
        intent_event_json TEXT NOT NULL,
        proposed_at REAL NOT NULL,
        trace_id TEXT NOT NULL,
        proposal_origin TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_panel_staged_proposals_artifact
    ON panel_staged_proposals(artifact_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS panel_confirm_idempotency (
        key TEXT PRIMARY KEY,
        response_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
]


class SameTurnExecutionError(RuntimeError):
    pass


class UnknownProposalError(LookupError):
    pass


class RestageRequiredError(UnknownProposalError):
    """A durable proposal whose producing binding is unproven must be staged again.

    Raised when a registry-bound compatibility write finds a proposal that is not
    stamped with the live compatibility binding (an unstamped legacy row, or the
    pre-registry sentinel): it cannot be proven to belong to the vault the confirm
    would write to, so it is refused rather than executed.
    """


class PanelReceiptPersistenceError(RuntimeError):
    """Neither outbox sink persisted the panel.action.* accountability receipt.

    Raised by :func:`_emit_projection_event` so
    :meth:`PanelConfirmationService.confirm` withholds the success ack rather
    than returning a ``receipt_id`` for a receipt that was never durable
    (P-5 receipt-before-ack; T-panel-confirm,
    ``docs/architecture/formal-model.md :: 2.1``). The panel confirm route maps
    this to a withheld-ack 500, mirroring T-capture's
    ``authority_receipt_persistence_failed`` (``app/api/routes/capture.py``).

    Carries the failed ``event_name`` and ``trace_id`` so the route can return a
    trace-correlatable withheld-ack detail (T-capture returns ``trace_id`` in
    its 500 body).
    """

    def __init__(
        self,
        message: str,
        *,
        event_name: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.event_name = event_name
        self.trace_id = trace_id


@dataclass
class StagedProposal:
    artifact_id: str
    intent_event: PanelIntentEvent
    proposed_at: float = field(default_factory=time.time)
    trace_id: str = ""
    # Proposal-scoped provenance — which surface staged this Panel proposal
    # (e.g. "canvas_coauthoring"). Distinct from the vault-note/frontmatter
    # ``origin`` field; Panel attribution must never overwrite artifact origin.
    proposal_origin: str | None = None
    # MVR-05B4c2: the vault binding that produced this proposal; ``None`` is an
    # unstamped legacy entry (visible only to the carrier-free view).
    binding_id: str | None = None


class CorrectionFields(BaseModel):
    enabled: bool = False
    corrected_action_id: str | None = None
    corrected_parameters: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _require_correction_payload(self) -> "CorrectionFields":
        if self.enabled and self.corrected_action_id is None and self.corrected_parameters is None:
            raise ValueError(
                "correction.enabled=true requires corrected_action_id or corrected_parameters"
            )
        return self


class ConfirmRequest(BaseModel):
    proposal_id: str = Field(min_length=1)
    artifact_id: str = Field(min_length=1)
    action: str
    idempotency_key: str = Field(min_length=1)
    correction: CorrectionFields | None = None
    expected_version: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_action(self) -> "ConfirmRequest":
        if self.action not in ("confirm", "reject"):
            raise ValueError(f"action must be 'confirm' or 'reject', got '{self.action}'")
        return self


class Receipt(BaseModel):
    receipt_id: str | None = None
    action_taken: str
    outcome: str
    timestamp: str
    message: str | None = None
    inverse_action: str | None = None


class BlockReason(BaseModel):
    gate: str
    message: str
    code: str | None = None


def _receipt_visibility_for(status: str) -> str:
    """Map a confirm outcome to its receipt-visibility posture.

    This is the receipt step of the inspect -> queue -> confirm -> receipt
    operational loop. The posture is a projection of where the durable receipt
    lives; it is not the durable authority store. Durable receipts are written
    to the vault AI-status callout by the runtime.
    """
    if status in ("executed", "logged"):
        return "durable_vault_visible"
    if status == "blocked":
        return "blocked_no_durable_receipt"
    if status == "rejected":
        return "none_rejected"
    return "none"


class ConfirmResponse(BaseModel):
    proposal_id: str
    artifact_id: str
    status: str
    outcome: str
    receipt: Receipt | None = None
    block_reason: BlockReason | None = None
    error: str | None = None
    idempotency_key: str
    events_emitted: list[str] = Field(default_factory=list)
    source_receipt: WriteReceipt | None = None
    source_state: str = "not_applied"
    projection_state: str = "not_required"
    downstream_state: str = "not_required"
    trace_id: str | None = None
    # Receipt-visibility posture for the operational loop. Derived from status
    # when not explicitly provided; the UI surfaces this as visibility, not as
    # durable approval/execution authority.
    receipt_visibility: str = ""

    @model_validator(mode="after")
    def _derive_receipt_visibility(self) -> "ConfirmResponse":
        if not self.receipt_visibility:
            self.receipt_visibility = _receipt_visibility_for(self.status)
        return self


class ProposalStore:
    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        retention_seconds: float | None = None,
    ) -> None:
        # Keyed by (producing binding, proposal id).
        self._proposals: dict[tuple[str | None, str], StagedProposal] = {}
        self._lock = threading.RLock()
        self._db_path = Path(db_path).expanduser() if db_path is not None else None
        self._retention_seconds = (
            float(retention_seconds)
            if retention_seconds is not None
            else _resolve_panel_staging_retention_seconds()
        )
        self._degraded_reason: str | None = None
        if self._db_path is not None:
            self._initialize()

    @classmethod
    def durable_default(cls) -> "ProposalStore":
        return cls(
            _resolve_panel_staging_db_path(),
            retention_seconds=_resolve_panel_staging_retention_seconds(),
        )

    @property
    def mode(self) -> str:
        if self._db_path is None:
            return "memory"
        if self.degraded:
            return "memory-degraded"
        return "sqlite"

    @property
    def degraded(self) -> bool:
        return self._degraded_reason is not None

    @property
    def degraded_reason(self) -> str | None:
        return self._degraded_reason

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        if self._db_path is None:
            raise RuntimeError("proposal store is memory-only")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self) -> None:
        try:
            with self._connect() as conn:
                for stmt in PANEL_STAGING_DDL:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT OR REPLACE INTO panel_confirmation_meta(key, value) VALUES (?, ?)",
                    ("schema_version", str(PANEL_STAGING_SCHEMA_VERSION)),
                )
                self._purge_expired(conn, now=time.time())
                rows = conn.execute(
                    """
                    SELECT proposal_id, artifact_id, intent_event_json, proposed_at,
                           trace_id, proposal_origin
                    FROM panel_staged_proposals
                    ORDER BY proposed_at ASC
                    """
                ).fetchall()
                conn.commit()
            self._proposals = {}
            for row in rows:
                stamp, event_json = _unwrap_durable(str(row["intent_event_json"]))
                self._proposals[(stamp, str(row["proposal_id"]))] = StagedProposal(
                    artifact_id=str(row["artifact_id"]),
                    intent_event=PanelIntentEvent.model_validate_json(event_json),
                    proposed_at=float(row["proposed_at"]),
                    trace_id=str(row["trace_id"] or ""),
                    proposal_origin=row["proposal_origin"],
                    binding_id=stamp,
                )
            self._degraded_reason = None
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel proposal store degraded to memory-only: %s", exc)

    def _purge_expired(self, conn: sqlite3.Connection, *, now: float) -> None:
        cutoff = now - self._retention_seconds
        conn.execute(
            "DELETE FROM panel_staged_proposals WHERE proposed_at < ?",
            (cutoff,),
        )

    def stage(
        self,
        proposal_id: str,
        proposal: StagedProposal,
        *,
        binding: str | None = _DEFAULT_BINDING,
    ) -> None:
        """Stage ``proposal`` stamped with its producing ``binding``.

        Every production stager is a carrier-free path, so the default stamp is the
        sealed compatibility binding. Only legacy-view stamps are written to the
        durable staging DB (keyed by proposal id alone); another binding's proposal
        is process-local.
        """

        binding = _resolve_stamp(binding)
        with self._lock:
            proposal.binding_id = binding
            self._proposals[(binding, proposal_id)] = proposal
        if self._db_path is None or self.degraded or not _is_legacy_binding(binding):
            return
        try:
            now_iso = _utc_now_iso()
            with self._connect() as conn:
                self._purge_expired(conn, now=time.time())
                conn.execute(
                    """
                    INSERT INTO panel_staged_proposals (
                        proposal_id, artifact_id, intent_event_json, proposed_at,
                        trace_id, proposal_origin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        artifact_id=excluded.artifact_id,
                        intent_event_json=excluded.intent_event_json,
                        proposed_at=excluded.proposed_at,
                        trace_id=excluded.trace_id,
                        proposal_origin=excluded.proposal_origin,
                        updated_at=excluded.updated_at
                    """,
                    (
                        proposal_id,
                        proposal.artifact_id,
                        _wrap_durable(binding, proposal.intent_event.model_dump_json()),
                        float(proposal.proposed_at),
                        proposal.trace_id,
                        proposal.proposal_origin,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel proposal store degraded to memory-only: %s", exc)

    def _find_key(
        self, proposal_id: str, binding: str | None
    ) -> tuple[str | None, str] | None:
        for candidate in _view_bindings(binding):
            if (candidate, proposal_id) in self._proposals:
                return (candidate, proposal_id)
        return None

    def get(self, proposal_id: str, *, binding: str | None = None) -> StagedProposal | None:
        with self._lock:
            key = self._find_key(proposal_id, binding)
            return self._proposals[key] if key is not None else None

    def items_for(self, binding: str | None = None) -> list[tuple[str, StagedProposal]]:
        """(proposal id, proposal) pairs in the ``binding`` view, oldest first."""

        views = _view_bindings(binding)
        with self._lock:
            return [
                (key[1], proposal)
                for key, proposal in self._proposals.items()
                if key[0] in views
            ]

    def remove(self, proposal_id: str, *, binding: str | None = None) -> None:
        with self._lock:
            key = self._find_key(proposal_id, binding)
            if key is None:
                return
            self._proposals.pop(key, None)
        if self._db_path is None or self.degraded:
            return
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM panel_staged_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                )
                conn.commit()
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel proposal store remove degraded to memory-only: %s", exc)

    def count_for_artifact(self, artifact_id: str, *, binding: str | None = None) -> int:
        return sum(
            1 for _id, proposal in self.items_for(binding) if proposal.artifact_id == artifact_id
        )

    def clear(self) -> None:
        with self._lock:
            self._proposals.clear()
        if self._db_path is None or self.degraded:
            return
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM panel_staged_proposals")
                conn.commit()
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel proposal store clear degraded to memory-only: %s", exc)


_DURABLE_KEY_SEPARATOR = "\x1f"


def _durable_key(binding: str | None, key: str) -> str:
    """The SQLite primary key for an idempotency row: binding-qualified.

    The table's key column is the conflict key, so a bare idempotency key would let
    a confirmation under binding B overwrite binding A's durable response across a
    rebind. Legacy (sentinel/unstamped) rows keep the bare key so pre-MVR-05B4c2
    rows remain readable.
    """

    if binding is None or binding == COMPATIBILITY_BINDING_ID:
        return key
    return f"{binding}{_DURABLE_KEY_SEPARATOR}{key}"


def _split_durable_key(durable: str, stamp: str | None) -> str:
    """The idempotency key of a durable row whose envelope records ``stamp``.

    Only strip a prefix that is exactly this row's own binding, so a legacy bare
    key that happens to contain the separator is preserved unchanged.
    """

    prefix = f"{stamp}{_DURABLE_KEY_SEPARATOR}" if stamp else None
    if prefix and stamp != COMPATIBILITY_BINDING_ID and durable.startswith(prefix):
        return durable[len(prefix):]
    return durable


class ConfirmIdempotencyStore:
    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        retention_seconds: float | None = None,
    ) -> None:
        # Keyed by (producing binding, idempotency key).
        self._cache: dict[tuple[str | None, str], ConfirmResponse] = {}
        self._lock = threading.RLock()
        self._db_path = Path(db_path).expanduser() if db_path is not None else None
        self._retention_seconds = (
            float(retention_seconds)
            if retention_seconds is not None
            else _resolve_panel_staging_retention_seconds()
        )
        self._degraded_reason: str | None = None
        if self._db_path is not None:
            self._initialize()

    @classmethod
    def durable_default(cls) -> "ConfirmIdempotencyStore":
        return cls(
            _resolve_panel_staging_db_path(),
            retention_seconds=_resolve_panel_staging_retention_seconds(),
        )

    @property
    def mode(self) -> str:
        if self._db_path is None:
            return "memory"
        if self.degraded:
            return "memory-degraded"
        return "sqlite"

    @property
    def degraded(self) -> bool:
        return self._degraded_reason is not None

    @property
    def degraded_reason(self) -> str | None:
        return self._degraded_reason

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        if self._db_path is None:
            raise RuntimeError("idempotency store is memory-only")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self) -> None:
        try:
            with self._connect() as conn:
                for stmt in PANEL_STAGING_DDL:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT OR REPLACE INTO panel_confirmation_meta(key, value) VALUES (?, ?)",
                    ("schema_version", str(PANEL_STAGING_SCHEMA_VERSION)),
                )
                self._purge_expired(conn, now=time.time())
                rows = conn.execute(
                    "SELECT key, response_json FROM panel_confirm_idempotency ORDER BY created_at ASC"
                ).fetchall()
                conn.commit()
            cache: dict[tuple[str | None, str], ConfirmResponse] = {}
            for row in rows:
                stamp, response_json = _unwrap_durable(str(row["response_json"]))
                cache[(stamp, _split_durable_key(str(row["key"]), stamp))] = (
                    ConfirmResponse.model_validate_json(response_json)
                )
            self._cache = cache
            self._degraded_reason = None
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel idempotency store degraded to memory-only: %s", exc)

    def _purge_expired(self, conn: sqlite3.Connection, *, now: float) -> None:
        cutoff = now - self._retention_seconds
        conn.execute(
            "DELETE FROM panel_confirm_idempotency WHERE created_at < ?",
            (cutoff,),
        )

    def get(self, key: str, *, binding: str | None = None) -> ConfirmResponse | None:
        with self._lock:
            for candidate in _view_bindings(binding):
                found = self._cache.get((candidate, key))
                if found is not None:
                    return found
        return None

    def responses_for(self, binding: str | None = None) -> list[ConfirmResponse]:
        """Cached responses in the ``binding`` view, oldest first."""

        views = _view_bindings(binding)
        with self._lock:
            return [resp for key, resp in self._cache.items() if key[0] in views]

    def set(
        self,
        key: str,
        response: ConfirmResponse,
        *,
        binding: str | None = _DEFAULT_BINDING,
    ) -> None:
        """Cache ``response`` stamped with its producing ``binding`` (default: sealed compat)."""

        binding = _resolve_stamp(binding)
        with self._lock:
            self._cache[(binding, key)] = response
        if self._db_path is None or self.degraded or not _is_legacy_binding(binding):
            return
        try:
            now = time.time()
            now_iso = _utc_now_iso()
            with self._connect() as conn:
                self._purge_expired(conn, now=now)
                conn.execute(
                    """
                    INSERT INTO panel_confirm_idempotency (
                        key, response_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        response_json=excluded.response_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        _durable_key(binding, key),
                        _wrap_durable(binding, response.model_dump_json()),
                        now,
                        now_iso,
                    ),
                )
                conn.commit()
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel idempotency store degraded to memory-only: %s", exc)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
        if self._db_path is None or self.degraded:
            return
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM panel_confirm_idempotency")
                conn.commit()
        except Exception as exc:
            self._degraded_reason = f"{type(exc).__name__}: {exc}"
            logger.warning("panel idempotency store clear degraded to memory-only: %s", exc)


def panel_staging_store_posture() -> dict[str, Any]:
    degraded_reasons = [
        reason
        for reason in (
            _proposal_store.degraded_reason,
            _idempotency_store.degraded_reason,
        )
        if reason
    ]
    paths = {
        str(path)
        for path in (_proposal_store.db_path, _idempotency_store.db_path)
        if path is not None
    }
    return {
        "proposal_store_mode": _proposal_store.mode,
        "idempotency_store_mode": _idempotency_store.mode,
        "degraded": bool(degraded_reasons),
        "degraded_reason": "; ".join(degraded_reasons) if degraded_reasons else None,
        "db_path": sorted(paths)[0] if paths else None,
        "pending_proposal_count": len(_proposal_store.items_for()),
        "idempotency_key_count": len(_idempotency_store.responses_for()),
    }


def _resolve_outbox_path() -> Path:
    env_path = os.getenv("INDEX_OUTBOX_PATH")
    if env_path:
        return Path(env_path)
    return Path(INDEX_OUTBOX_PATH)


def _emit_projection_event(
    event_name: str,
    payload: dict[str, Any],
    trace_id: str,
    outbox_path: Path | None = None,
) -> str:
    evt = make_outbox_event(
        event=event_name,
        source="panel_agent.confirmation",
        # MVR-05B4c2: the confirm path is the carrier-free compatibility write; every
        # receipt it emits is stamped with the sealed compatibility binding.
        payload=stamp_producing_binding(payload),
        trace_id=trace_id,
        event_provenance=_configured_event_provenance(),
    )
    # Receipt-before-ack (P-5, T-panel-confirm): the JSONL audit log is the
    # required local accountability sink; the DB outbox is mirrored when a pg
    # backend / DSN is configured (same pattern as panel_agent/runtime.py). At
    # least one sink must persist the panel.action.* receipt before confirm()
    # acknowledges — a swallowed failure that still returned event_id would ack
    # a lost receipt. Mirrors capture.py::_emit_capture_event.
    resolved = outbox_path or _resolve_outbox_path()
    emitted = False
    try:
        emitted = append_jsonl_outbox_event(
            resolved, evt, default_source="panel_agent.confirmation"
        )
    except Exception as exc:
        logger.warning(
            "projection event jsonl write failed event=%s err=%s", event_name, exc
        )

    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    db_url = os.getenv("DATABASE_URL") or os.getenv("DB_DSN")
    if backend == "pg" or db_url:
        outbox_evt = coerce_outbox_event(evt, default_source="panel_agent.confirmation")
        if outbox_evt is not None:
            try:
                stored_id = write_outbox_event(
                    outbox_evt,
                    idempotency_key=derive_idempotency_key(
                        outbox_evt.event, outbox_evt.event_id, EVENT_ID_FINGERPRINT
                    ),
                    producer="shared.panel.confirmation",
                )
                emitted = emitted or bool(stored_id)
            except Exception as exc:
                logger.warning(
                    "projection event db outbox write failed event=%s err=%s",
                    event_name,
                    exc,
                )

    if not emitted:
        raise PanelReceiptPersistenceError(
            f"panel {event_name} receipt was not persisted to any outbox sink",
            event_name=event_name,
            trace_id=trace_id,
        )
    return evt.event_id


def _event_name(event: Any) -> str:
    if isinstance(event, dict):
        return str(event.get("event") or event.get("event_type") or "")
    return str(getattr(event, "event", None) or getattr(event, "event_type", None) or "")


def _event_receipt_id(event: Any) -> str | None:
    payload: Any = None
    if isinstance(event, dict):
        explicit = event.get("event_id")
        payload = event.get("payload")
    else:
        explicit = getattr(event, "event_id", None)
        payload = getattr(event, "payload", None)
    if explicit:
        return str(explicit)
    if isinstance(payload, dict) and payload.get("receipt_id"):
        return str(payload.get("receipt_id"))
    return None


def _first_event_receipt_id(events: list[Any], event_name: str) -> str | None:
    for event in events:
        if _event_name(event) == event_name:
            receipt_id = _event_receipt_id(event)
            if receipt_id:
                return receipt_id
    return None


def _resolve_note_file(note_path: str | None) -> Path | None:
    if not note_path:
        return None
    vault_root_env = os.getenv("VAULT_ROOT") or os.getenv("WATCHER_VAULT_PATH")
    candidate = Path(note_path)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    if vault_root_env:
        candidate = Path(vault_root_env).expanduser() / note_path
        if candidate.exists():
            return candidate
    return None


def staged_proposal_note_file(proposal_id: str) -> Path | None:
    """The vault file a staged proposal's confirm/reject would write, if resolvable."""

    proposal = _service._proposals.get(proposal_id)
    if proposal is None:
        return None
    return _resolve_note_file(proposal.intent_event.payload.note.path)


def _write_rejected_projection(proposal: StagedProposal) -> None:
    """Remove the proposed checkbox from the vault on rejection (no execution receipt)."""
    note_path = proposal.intent_event.payload.note.path
    note_file = _resolve_note_file(note_path)
    if note_file is None:
        return
    try:
        current = note_file.read_text(encoding="utf-8")
    except OSError:
        return

    action_ids = {
        stable_action_id(a.label)
        for a in proposal.intent_event.payload.actions
    }
    annotated = annotate_action_ids(current)
    updated = remove_actions_from_markdown(annotated, action_ids)

    now_iso = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
    receipt_lines = [
        f"❌ {a.label} — dismissed — {now_iso}"
        for a in proposal.intent_event.payload.actions
    ]
    if receipt_lines:
        updated = write_receipts(updated, receipt_lines)

    try:
        note_file.write_text(updated, encoding="utf-8")
    except OSError:
        logger.debug("rejected projection vault write failed note_path=%s", note_path)


def _apply_correction(
    intent_event: "PanelIntentEvent",
    correction: CorrectionFields,
) -> "PanelIntentEvent":
    """Return a deep copy of intent_event with the correction applied.

    If correction.corrected_action_id is set, that action becomes the selected
    action for confirmation. If corrected_parameters is also set, parameters are
    merged into the selected action only. The original proposal is never mutated.
    """
    corrected = intent_event.model_copy(deep=True)
    for action in corrected.payload.actions:
        target = correction.corrected_action_id is None or action.id == correction.corrected_action_id
        if correction.corrected_action_id is not None:
            action.checked = target
        if target and correction.corrected_parameters is not None and action.mapping is not None:
            action.mapping.params = {**action.mapping.params, **correction.corrected_parameters}
    return corrected


def _write_blocked_projection(
    proposal: StagedProposal,
    gate: str,
    reason: str,
) -> None:
    """Write blocked receipt to AI status callout; preserve the proposed checkbox."""
    note_path = proposal.intent_event.payload.note.path
    note_file = _resolve_note_file(note_path)
    if note_file is None:
        return
    try:
        current = note_file.read_text(encoding="utf-8")
    except OSError:
        return

    now_iso = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
    receipt_lines = [
        f"🚫 {a.label} — blocked — gate: {gate} — {now_iso}"
        for a in proposal.intent_event.payload.actions
    ]
    if reason:
        receipt_lines.append(f"Reason: {reason}")

    updated = write_receipts(current, receipt_lines)
    try:
        note_file.write_text(updated, encoding="utf-8")
    except OSError:
        logger.debug("blocked projection vault write failed note_path=%s", note_path)


def _build_confirmation_response(request: ConfirmRequest, proposal: StagedProposal, result: Any) -> ConfirmResponse:
    emitted_events = list(result.emitted_events or [])
    events = [_event_name(e) for e in emitted_events]

    # Execution requires a checked action that actually triggered. Empty
    # results and no-match/log events record a decision, not execution.
    checked_actions = [a for a in result.actions if a.checked]
    any_triggered = any(a.status == "triggered" for a in checked_actions)

    now_iso = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")

    is_corrected = bool(request.correction and request.correction.enabled)
    correction_note = "corrected" if is_corrected else None
    receipt_id: str | None

    if not any_triggered:
        # Logged outcome: emit panel.action.logged if not already present
        if "panel.action.logged" not in events:
            receipt_id = _emit_projection_event(
                "panel.action.logged",
                {
                    "note_uuid": proposal.intent_event.payload.note.uuid,
                    "note_path": proposal.intent_event.payload.note.path,
                    "proposal_id": request.proposal_id,
                },
                trace_id=proposal.trace_id or request.idempotency_key,
            )
            events.append("panel.action.logged")
        else:
            receipt_id = _first_event_receipt_id(emitted_events, "panel.action.logged")
            if receipt_id is None:
                receipt_id = _emit_projection_event(
                    "panel.action.logged",
                    {
                        "note_uuid": proposal.intent_event.payload.note.uuid,
                        "note_path": proposal.intent_event.payload.note.path,
                        "proposal_id": request.proposal_id,
                    },
                    trace_id=proposal.trace_id or request.idempotency_key,
                )
        receipt = Receipt(
            receipt_id=receipt_id,
            action_taken="confirm",
            outcome="logged",
            timestamp=now_iso,
            message=correction_note,
        )
        resp = ConfirmResponse(
            proposal_id=request.proposal_id,
            artifact_id=request.artifact_id,
            status="logged",
            outcome="logged",
            receipt=receipt,
            idempotency_key=request.idempotency_key,
            events_emitted=events,
        )
    else:
        # Executed outcome: extract inverse_action from result if declared.
        inverse_action: str | None = None
        for action_result in result.actions:
            inv = (action_result.details or {}).get("inverse_action_id")
            if inv:
                inverse_action = str(inv)
                break

        receipt_id = request.idempotency_key
        if "panel.action.logged" not in events:
            receipt_id = _emit_projection_event(
                "panel.action.logged",
                {
                    "note_uuid": proposal.intent_event.payload.note.uuid,
                    "note_path": proposal.intent_event.payload.note.path,
                    "proposal_id": request.proposal_id,
                    "status": "success",
                    "outcome": "success",
                },
                trace_id=proposal.trace_id or request.idempotency_key,
            )
            events.append("panel.action.logged")
        else:
            receipt_id = _first_event_receipt_id(emitted_events, "panel.action.logged") or receipt_id

        receipt = Receipt(
            receipt_id=receipt_id,
            action_taken="confirm",
            outcome="success",
            timestamp=now_iso,
            inverse_action=inverse_action,
            message=correction_note,
        )
        resp = ConfirmResponse(
            proposal_id=request.proposal_id,
            artifact_id=request.artifact_id,
            status="executed",
            outcome="success",
            receipt=receipt,
            idempotency_key=request.idempotency_key,
            events_emitted=events,
        )

    return resp


class PanelConfirmationService:
    def __init__(
        self,
        proposal_store: ProposalStore,
        idempotency_store: ConfirmIdempotencyStore,
        write_guard: WriteGuard | None = None,
        same_turn_ttl: float = SAME_TURN_TTL_SECONDS,
    ) -> None:
        self._proposals = proposal_store
        self._idempotency = idempotency_store
        self._guard = write_guard or DEFAULT_WRITE_GUARD
        self._ttl = same_turn_ttl

    def confirm(self, request: ConfirmRequest, *, vault_root: Path | None = None, source_receipt_sink: Callable[[WriteReceipt], None] | None = None) -> ConfirmResponse:
        live = live_compatibility_binding_id()
        # Once a registry binding is live, only a response stamped with that exact
        # binding is a replay of this vault's operation; an unstamped or other-binding
        # row (e.g. written before the rebind) is never returned for it.
        cached = self._idempotency.get(
            request.idempotency_key, binding=None if live == COMPATIBILITY_BINDING_ID else live
        )
        if cached is not None:
            return cached

        proposal = self._proposals.get(request.proposal_id)
        if proposal is None:
            raise UnknownProposalError(request.proposal_id)

        if live != COMPATIBILITY_BINDING_ID and proposal.binding_id != live:
            raise RestageRequiredError(request.proposal_id)

        if proposal.artifact_id != request.artifact_id:
            raise ValueError("proposal does not belong to artifact_id")

        if (time.time() - proposal.proposed_at) < self._ttl:
            raise SameTurnExecutionError(
                "same-turn execution is not allowed — proposal was staged in the current interaction window"
            )

        try:
            self._guard.assert_writes_allowed("panel.confirm")
        except WritesBlockedError as exc:
            if request.action == "reject":
                # Rejection is a user decision, not an execution; vault write is safe even when
                # execution is blocked, but we still honour WriteGuard to keep the single-writer
                # rule uniform. Skip vault write; record rejected outcome without receipt.
                resp = ConfirmResponse(
                    proposal_id=request.proposal_id,
                    artifact_id=request.artifact_id,
                    status="rejected",
                    outcome="rejected",
                    idempotency_key=request.idempotency_key,
                    events_emitted=[],
                )
                self._idempotency.set(request.idempotency_key, resp, binding=live)
                self._proposals.remove(request.proposal_id)
                return resp
            _write_blocked_projection(
                proposal,
                gate="writeguard",
                reason=str(exc),
            )
            _emit_projection_event(
                "panel.action.blocked",
                {
                    "note_uuid": proposal.intent_event.payload.note.uuid,
                    "note_path": proposal.intent_event.payload.note.path,
                    "gate": "writeguard",
                    "reason": str(exc),
                    "proposal_id": request.proposal_id,
                },
                trace_id=proposal.trace_id or request.idempotency_key,
            )
            resp = ConfirmResponse(
                proposal_id=request.proposal_id,
                artifact_id=request.artifact_id,
                status="blocked",
                outcome="blocked",
                block_reason=BlockReason(gate="writeguard", message=str(exc)),
                idempotency_key=request.idempotency_key,
                events_emitted=["panel.action.blocked"],
            )
            self._idempotency.set(request.idempotency_key, resp, binding=live)
            # A WriteGuard block is transient (health/maintenance lock), not a
            # terminal decision: keep the proposal staged (in-memory + DB) so a
            # post-reopen retry resolves the proposal instead of failing as
            # unknown_proposal. Only reject/execution outcomes drop the staging.
            return resp

        if request.action == "reject":
            _write_rejected_projection(proposal)
            resp = ConfirmResponse(
                proposal_id=request.proposal_id,
                artifact_id=request.artifact_id,
                status="rejected",
                outcome="rejected",
                idempotency_key=request.idempotency_key,
                events_emitted=[],
            )
            self._idempotency.set(request.idempotency_key, resp, binding=live)
            self._proposals.remove(request.proposal_id)
            return resp

        import app.panel.confirmation as _self_mod

        event = proposal.intent_event
        if request.correction and request.correction.enabled:
            event = _apply_correction(event, request.correction)
        # Preserve legacy direct consumers while threading a supplied source
        # precondition unchanged into the real writer. The root is server-owned.
        runtime_kwargs: dict[str, Any] = {}
        if request.expected_version is not None:
            runtime_kwargs["expected_version"] = request.expected_version
        if vault_root is not None:
            runtime_kwargs["vault_root"] = vault_root
        if source_receipt_sink is not None:
            runtime_kwargs["source_receipt_sink"] = source_receipt_sink
        result = _self_mod.execute_panel_intent(event, **runtime_kwargs)
        source_receipt = getattr(result, "source_receipt", None)
        source_state = getattr(result, "source_state", "not_applied")
        projection_state = getattr(result, "projection_state", "not_required")
        source_failure = getattr(result, "source_failure", None)
        if source_failure:
            # The note was not updated, but an effect outside it may have taken place.
            completed = list(getattr(result, "emitted_events", None) or [])
            receipt_id = _first_event_receipt_id(completed, "panel.action.logged")
            resp = ConfirmResponse(
                proposal_id=request.proposal_id, artifact_id=request.artifact_id,
                status=source_failure, outcome=source_failure,
                error=getattr(result, "acknowledgement_error", None) or "panel_source_reconciliation_required",
                receipt=Receipt(
                    receipt_id=receipt_id, action_taken="confirm", outcome="success",
                    timestamp=datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                ) if receipt_id else None,
                events_emitted=[_event_name(event) for event in completed],
                trace_id=proposal.trace_id or request.idempotency_key,
                idempotency_key=request.idempotency_key,
                source_receipt=source_receipt, source_state=source_state,
                projection_state=projection_state,
                downstream_state=getattr(result, "downstream_state", "unknown"),
            )
            self._idempotency.set(request.idempotency_key, resp, binding=live)
            if source_state in {"committed", "unknown"}:
                self._proposals.remove(request.proposal_id)
            return resp
        try:
            resp = _build_confirmation_response(request, proposal, result)
        except Exception as exc:
            # All confirmation acknowledgement follows the known source result.
            # Retain/cache that factual receipt before returning a recoverable
            # outcome; it must never become a fresh pending proposal again.
            if source_receipt is None and source_state != "unknown":
                raise
            resp = ConfirmResponse(
                proposal_id=request.proposal_id, artifact_id=request.artifact_id,
                status="recovery_required", outcome="recovery_required",
                error="authority_receipt_persistence_failed" if isinstance(exc, PanelReceiptPersistenceError) else "confirmation_acknowledgement_failed",
                trace_id=getattr(exc, "trace_id", None) or proposal.trace_id or request.idempotency_key,
                idempotency_key=request.idempotency_key,
                source_receipt=source_receipt, source_state=source_state,
                projection_state="rebuild_required", downstream_state=getattr(result, "downstream_state", "unknown"),
            )
        resp.source_receipt = source_receipt
        resp.source_state = source_state
        if resp.status != "recovery_required":
            resp.projection_state = projection_state
        resp.downstream_state = getattr(result, "downstream_state", "not_required")
        self._idempotency.set(request.idempotency_key, resp, binding=live)
        self._proposals.remove(request.proposal_id)
        return resp


_proposal_store = ProposalStore.durable_default()
_idempotency_store = ConfirmIdempotencyStore.durable_default()
_service = PanelConfirmationService(_proposal_store, _idempotency_store)

__all__ = [
    "BlockReason",
    "ConfirmIdempotencyStore",
    "ConfirmRequest",
    "ConfirmResponse",
    "PanelConfirmationService",
    "PanelReceiptPersistenceError",
    "panel_staging_store_posture",
    "ProposalStore",
    "Receipt",
    "RestageRequiredError",
    "SameTurnExecutionError",
    "StagedProposal",
    "UnknownProposalError",
    "_idempotency_store",
    "_proposal_store",
    "_service",
]
