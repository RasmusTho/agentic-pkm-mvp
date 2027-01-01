from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.agents.panel_agent.agent import run_panel_intent_for_note
from app.agents.panel_agent.runtime import PanelRuntimeResult, execute_panel_intent
from app.events.panel import PanelIntentEvent
from app.services.outbox import coerce_outbox_event, derive_idempotency_key, payload_fingerprint, write_outbox_event
from app.objects import DomainObject, ObjectStore
from app.rebuildability.product_total_loss import capture_source_frontmatter
from scripts.yaml_roundtrip import load_frontmatter


@dataclass
class PanelNoteExecutionResult:
    intent_events: list[PanelIntentEvent]
    runtime_results: list[PanelRuntimeResult]

    @property
    def emitted_events(self) -> list[object]:
        emitted: list[object] = []
        for result in self.runtime_results:
            emitted.extend(list(result.emitted_events or []))
        return emitted

    @property
    def emitted_count(self) -> int:
        return len(self.intent_events) + sum(len(result.emitted_events or []) for result in self.runtime_results)


def use_db_outbox() -> bool:
    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    return backend == "pg" or bool(os.getenv("DATABASE_URL") or os.getenv("DB_DSN"))


def refresh_panel_note_object(
    *,
    note_uuid: str,
    note_path: Path,
    raw_text: str,
    trace_id: str,
    vault_root: Path,
) -> None:
    from app.knowledge.profile_authority_store import assert_profile_note_ingestible

    resolved_root = os.path.realpath(vault_root.expanduser(), strict=True)
    expanded_path = os.path.expanduser(os.fspath(note_path))
    resolved_path = os.path.realpath(expanded_path, strict=True)
    root_prefix = resolved_root if resolved_root.endswith(os.sep) else resolved_root + os.sep
    if resolved_path == resolved_root or not resolved_path.startswith(root_prefix):
        raise ValueError("Profile Note path is outside its vault")
    frontmatter, _ = load_frontmatter(raw_text)
    source_uuid = (
        frontmatter.get("uuid") or frontmatter.get("id")
        if isinstance(frontmatter, dict)
        else None
    )
    assert_profile_note_ingestible(
        Path(resolved_root),
        Path(resolved_path).relative_to(Path(resolved_root)).as_posix(),
        str(source_uuid) if source_uuid else None,
        source_text=raw_text,
    )

    # Stored metadata must be JSON: YAML turns an unquoted date into a date object,
    # which would fail the database write after the scan has been admitted.
    stored_frontmatter = capture_source_frontmatter(raw_text)

    store = ObjectStore()
    existing = store.get_object(note_uuid)
    payload = dict(existing.payload or {}) if existing is not None else {}
    payload.update(
        {
            "raw_text": raw_text,
            "frontmatter": stored_frontmatter if stored_frontmatter is not None else {},
            "origin": "vault",
        }
    )
    if existing is None:
        obj = DomainObject(
            uuid=note_uuid,
            kind="note",
            payload=payload,
            source_ref=str(note_path),
            created_at=datetime.now(timezone.utc),
        )
    else:
        existing.payload = payload
        existing.source_ref = str(note_path)
        obj = existing
    store.save_object(obj, emit_outbox=False, trace_id=trace_id or None)


def run_panel_note_execution(
    note_uuid: str,
    *,
    trace_id: str | None = None,
    outbox_path: Path | None = None,
    vault_root: Path | None = None,
    vault_uuid: str | None = None,
    persist_created_to_db: bool = False,
    trigger: str = "cli",
    producing_binding_id: str | None = None,
) -> PanelNoteExecutionResult:
    intent_events = run_panel_intent_for_note(
        note_uuid,
        trace_id=trace_id,
        trigger=trigger,
        write_outbox=True,
        outbox_path=outbox_path,
    )
    if persist_created_to_db:
        for event in intent_events:
            outbox_event = coerce_outbox_event(event, default_source="panel_agent")
            if outbox_event is None:
                continue
            # Content-derived key (#2881), not EVENT_ID_FINGERPRINT: the intent
            # event's own `event_id` is random per construction, so keying on
            # it would never let the DB's `ON CONFLICT (id) DO NOTHING` (KERNEL-02)
            # dedup a redelivered scan of the same unchanged panel block. Keyed
            # on the note + stable panel-block identity + panel payload content
            # instead, mirroring the JSONL-sink dedup in
            # `run_panel_intent_for_note` so both sinks converge on the same
            # logical observation.
            source_id = f"{outbox_event.payload.get('note', {}).get('uuid', '')}:{outbox_event.payload.get('panel', {}).get('panel_id', '')}"
            write_outbox_event(
                outbox_event,
                idempotency_key=derive_idempotency_key(
                    outbox_event.event,
                    source_id or outbox_event.event_id,
                    payload_fingerprint(outbox_event.payload, exclude=("trace_id",)),
                ),
                required_db=True,
                producer="shared.panel_agent.execution",
            )
    # Thread the caller's already-resolved vault (the watcher/outbox-worker path
    # resolves it through its own canonical resolver) into the runtime so writeback
    # targets the bound vault without the panel runtime re-reading the env (#2476).
    # MVR-05B4c2: a dispatch that knows its producing binding stamps it on the
    # receipts it emits; a carrier-free run omits it (live compatibility binding).
    binding_kwargs = (
        {"producing_binding_id": producing_binding_id} if producing_binding_id else {}
    )
    runtime_results = [
        execute_panel_intent(
            event,
            outbox_path=outbox_path,
            vault_root=vault_root,
            vault_uuid=vault_uuid,
            **binding_kwargs,
        )
        for event in intent_events
    ]
    return PanelNoteExecutionResult(intent_events=intent_events, runtime_results=runtime_results)


__all__ = [
    "PanelNoteExecutionResult",
    "refresh_panel_note_object",
    "run_panel_note_execution",
    "use_db_outbox",
]
