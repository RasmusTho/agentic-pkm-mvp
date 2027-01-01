from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic import BaseModel, ConfigDict, Field

from app.agents.panel.filters import strip_ai_panels
from app.agents.panel.writeback import (
    annotate_action_ids,
    new_option_id,
    recorded_only_receipt,
    remove_actions_from_markdown,
    stable_action_id,
    strip_ai_status_block,
    upsert_executed_ids,
    write_receipts,
)
from app.agents.panel.parser import parse_panel
from app.agents.panel_agent.graph import (
    REVIEW_LIST_WRITE_FAILED,
    commit_action_acknowledgements,
    run_panel_graph,
)
from app.agents.panel_agent.intent import PanelActionIntent
from app.agents.panel_agent.planning import plan_panel_actions
from app.agents.panel_agent.settings import get_panel_agent_decider, get_panel_agent_pipeline
from app.agents.panel_agent.state import PanelAgentState
from app.agents.panel_agent.wiring import get_default_action_wiring
from app.components.settings.panel_actions_loader import load_panel_action_catalog
from app.config.paths import VaultRootMisconfiguredError, resolve_optional_vault_root
from app.events.panel import (
    NoteRef,
    PanelIntentAction,
    PanelIntentEvent,
    PanelLogEntry,
    PanelRuntimeActionResult,
)
from app.events.provenance import EventProvenance
from app.events.schema import make_outbox_event
from app.outbox.dispatch_topics import HANDLED_DISPATCH_TOPICS
from app.outbox.events import INDEX_OUTBOX_PATH
from app.services.outbox import (
    EVENT_ID_FINGERPRINT,
    append_jsonl_outbox_event,
    coerce_outbox_event,
    derive_idempotency_key,
    write_outbox_event,
)
from app.services.review_list import QUEUE_REVIEW_ACTION_ID
from app.objects import ObjectStore
from app.knowledge.contracts import WriteReceipt
from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.write_ops import read_note_text_with_version, write_note_from_absolute
from app.write_guard import DEFAULT_WRITE_GUARD, WritesBlockedError

logger = logging.getLogger(__name__)


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)

# No-match dedup marker (issue #1012). Char class follows #979 pattern: [A-Za-z0-9_.-]+
_NO_MATCH_MARKER_TPL = "<!--ai:no-match={hash}-->"
_FALLBACK_REASONS = {
    "unmapped_action", "unknown_mapping", "ambiguous_action", "watcher_not_allowed",
    "trust_verb_missing", "trust_verb_invalid", "admission_required",
    REVIEW_LIST_WRITE_FAILED,
}
# Reasons the owner reads in the note as a sentence instead of a code.
_FALLBACK_TEXT = {REVIEW_LIST_WRITE_FAILED: "could not be added to the Review list"}


def _no_match_marker(instruction: str) -> str:
    h = hashlib.sha256(instruction.encode("utf-8")).hexdigest()[:16]
    return _NO_MATCH_MARKER_TPL.format(hash=h)


def _has_no_match_marker(text: str, instruction: str) -> bool:
    return _no_match_marker(instruction) in text


def _is_repeatable(action: PanelIntentAction) -> bool:
    """Whether an earlier run of this action must not block a new one."""
    return action.id == "profile.apply_proposal" or (
        action.mapping is not None and action.mapping.id == QUEUE_REVIEW_ACTION_ID
    )


def _has_receiver(result: PanelRuntimeActionResult, action: PanelIntentAction | None) -> bool:
    """Whether something picks up this action's event and carries the action out."""
    if result.status == "triggered":
        return True
    mapping = action.mapping if action is not None else None
    return mapping is not None and mapping.downstream_event in HANDLED_DISPATCH_TOPICS


def _resolve_note_file(note_path_str: str | None, vault_root: Path | None) -> Path | None:
    """Resolve the vault file path for a note, or return None if unresolvable."""
    if not note_path_str:
        return None
    candidate = Path(note_path_str)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    if vault_root:
        candidate = vault_root / note_path_str
        if candidate.exists():
            return candidate
    return None


def _resolve_outbox_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_path = os.getenv("INDEX_OUTBOX_PATH")
    if env_path:
        return Path(env_path)
    return Path(INDEX_OUTBOX_PATH)


def _write_db_outbox_events(events: Iterable[Any]) -> None:
    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    db_url = os.getenv("DATABASE_URL") or os.getenv("DB_DSN")
    if backend != "pg" and not db_url:
        return
    for event in events:
        outbox_event = coerce_outbox_event(event, default_source="panel_agent.runtime")
        if outbox_event is None:
            continue
        try:
            write_outbox_event(
                outbox_event,
                idempotency_key=derive_idempotency_key(
                    outbox_event.event, outbox_event.event_id, EVENT_ID_FINGERPRINT
                ),
                producer="shared.panel_agent.runtime",
            )
        except Exception as exc:
            print(f"WARN: failed to enqueue DB outbox event {outbox_event.event}: {exc}")


def _persist_log(note: NoteRef, log_entry: PanelLogEntry) -> None:
    store = ObjectStore()
    existing = store.get_object(note.uuid)
    if existing is None:
        return
    payload = dict(existing.payload or {})
    logs = list(payload.get("panel_logs") or [])
    logs.append(log_entry.model_dump(mode="json"))
    payload["panel_logs"] = logs
    existing.payload = payload
    store.save_object(existing, emit_outbox=False, trace_id=log_entry.trace_id)


class PanelRuntimeResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    intent: PanelIntentEvent
    actions: list[PanelRuntimeActionResult] = Field(default_factory=list)
    emitted_events: list[Any] = Field(default_factory=list)
    log_entry: PanelLogEntry | None = None
    source_receipt: WriteReceipt | None = None
    source_state: str = "not_applied"
    source_failure: str | None = None
    projection_state: str = "not_required"
    downstream_state: str = "not_required"
    acknowledgement_error: str | None = None


def _append_outbox_events(outbox: Path, events: Iterable[Any]) -> None:
    for event in events:
        if not append_jsonl_outbox_event(outbox, event, default_source="panel_agent.runtime"):
            raise RuntimeError("Panel notification was not persisted")


def _source_write_failed(
    state: PanelAgentState,
    intent_event: PanelIntentEvent,
    emitted_events: list[Any],
    outbox: Path,
    *,
    source_failure: str,
    source_state: str = "not_applied",
    source_receipt: WriteReceipt | None = None,
) -> PanelRuntimeResult:
    """Report a failed note write, and keep the receipts of effects that did take place.

    A note can already be on the Review list when its own text turns out to be unwritable.
    That effect stays, so its receipt is saved here. Every other event waited for the note
    write and is dropped with it.
    """
    completed_ids = {r.id for r in state.action_results if (r.details or {}).get("completed_effect")}
    completed = [
        event
        for event in emitted_events
        if getattr(event, "event", None) == "panel.action.logged"
        and ((event.payload or {}).get("action") or {}).get("id") in completed_ids
    ]
    acknowledgement_error = None
    try:
        _write_db_outbox_events(completed)
        _append_outbox_events(outbox, completed)
    except Exception:
        completed = []
        source_failure = "recovery_required"
        acknowledgement_error = "authority_receipt_persistence_failed"
    return PanelRuntimeResult(
        intent=intent_event,
        actions=state.action_results,
        emitted_events=completed,
        source_receipt=source_receipt,
        source_state=source_state,
        source_failure=source_failure,
        acknowledgement_error=acknowledgement_error,
    )


def execute_panel_intent(
    intent_event: PanelIntentEvent,
    *,
    outbox_path: Path | None = None,
    vault_root: Path | None = None,
    vault_uuid: str | None = None,
    allow_legacy_promotion_without_trust_verb: bool = False,
    producing_binding_id: str | None = None,
    expected_version: str | None = None,
    source_receipt_sink: Callable[[WriteReceipt], None] | None = None,
) -> PanelRuntimeResult:
    # Guard-at-seam (#2808, formal-model.md Divergence F-A): assert WriteGuard
    # here, at the write seam itself, before any filesystem mutation. API
    # callers (PanelConfirmationService, CheckboxProjectionService) already
    # assert caller-side before invoking this function — that stays as
    # defense-in-depth (distinct action strings). This is the only assert that
    # covers the CLI (`panel run`/`panel run-many`) and outbox-worker
    # (`PANEL_SCAN_REQUESTED`) production call sites, which reach this seam
    # with no caller-side guard. Raising here (rather than swallowing) keeps
    # the contract uniform with the sibling guarded writers: callers that want
    # a soft "blocked" outcome catch `WritesBlockedError` themselves.
    DEFAULT_WRITE_GUARD.assert_writes_allowed("panel.writeback")
    source_intent_event = intent_event
    source_actions = list(intent_event.payload.actions)
    policy_flags = {
        "execution_mode": "watcher" if intent_event.source.trigger == "watcher" else "manual",
        "allow_legacy_promotion_without_trust_verb": allow_legacy_promotion_without_trust_verb,
        "defer_action_acknowledgement": True,
    }
    resolved_outbox = _resolve_outbox_path(outbox_path)
    catalog = load_panel_action_catalog()
    wiring = get_default_action_wiring()
    store = ObjectStore()
    note_obj = store.get_object(intent_event.payload.note.uuid)
    note_text = ""
    executed_ids: set[str] = set()
    if note_obj:
        payload = note_obj.payload or {}
        note_text = str(payload.get("raw_text") or payload.get("text") or "")
        executed_ids = set(payload.get("executed_action_ids") or [])

    original_action_count = len(source_actions)
    # Filter executed actions. Accept both formats in executed_ids:
    #   - stable_action_id hash of action.label (new format written by upsert_executed_ids)
    #   - action.id string (legacy format from notes written before #1204)
    # Both checks are required so restart deduplication is backward-compatible.
    from app.agents.panel.writeback import stable_action_id
    actions = [
        action
        for action in source_actions
        if _is_repeatable(action)
        or (
            stable_action_id(action.label) not in executed_ids
            and action.id not in executed_ids
        )
    ]
    converged_rerun = bool(executed_ids) and original_action_count > 0 and not actions
    payload = intent_event.payload.model_copy(update={"actions": list(actions)})
    intent_event = intent_event.model_copy(update={"payload": payload})
    panel_hints = [
        {"id": action.id, "label": action.label, "checked": action.checked} for action in actions
    ]
    # Vault resolution (#2476): prefer an explicitly-passed, already-resolved
    # ``vault_root`` (the watcher/outbox-worker path threads the vault it resolved
    # through its own canonical resolver — see app/workers/outbox_worker.py) and
    # otherwise funnel through the canonical optional resolver. This removes the
    # pre-#2476 bare ``os.getenv("VAULT_ROOT") or os.getenv("WATCHER_VAULT_PATH")``
    # read that silently bypassed the canonical resolver and could bind a stale
    # vault. The same shape (prefer the passed-in vault, else resolve) is used by
    # cognition._resolve_vault_root, which prefers state.vault_root.
    #
    # Note dedup (_resolve_note_file) and writeback (_apply_note_writeback /
    # write_companion) all consume this value, so a convergent source is
    # load-bearing for write-to-correct-vault. resolve_optional_vault_root()
    # returns None when no vault is bound and raises only on a set-but-missing
    # path (caught here and treated as no-vault, mirroring cognition.py).
    #
    # The standalone WATCHER_VAULT_PATH fallback that used to live here is dropped:
    # WATCHER_VAULT_PATH is the watcher's env var (app/watcher/config.py), and the
    # watcher-driven chain now passes its already-resolved vault down explicitly
    # rather than having the panel runtime re-read the env directly.
    if vault_root is None:
        try:
            vault_root = resolve_optional_vault_root()
        except VaultRootMisconfiguredError:
            vault_root = None

    # An operation caller's version is a precondition, never a hint to replace
    # with a newer read. Check before preparing any downstream effects; HKA
    # repeats the comparison atomically at the source mutation boundary.
    if expected_version is not None:
        note_file = _resolve_note_file(source_intent_event.payload.note.path, vault_root)
        if note_file is None or vault_root is None:
            return PanelRuntimeResult(intent=intent_event, source_failure="not_found")
        _, observed_version = read_note_text_with_version(note_file)
        if observed_version != expected_version:
            return PanelRuntimeResult(intent=intent_event, source_failure="conflicted")

    if any(action.id == "profile.apply_proposal" for action in source_actions):
        from app.agents.profile_agent.runtime import execute_profile_panel_actions

        profile_action_results = execute_profile_panel_actions(
            source_actions,
            note_path=source_intent_event.payload.note.path,
            vault_root=vault_root,
        )
        if any(result.status == "triggered" for result in profile_action_results):
            note_file = _resolve_note_file(source_intent_event.payload.note.path, vault_root)
            if note_file is not None and vault_root is not None:
                try:
                    from app.agents.panel_agent.execution import refresh_panel_note_object

                    refresh_panel_note_object(
                        note_uuid=source_intent_event.payload.note.uuid,
                        note_path=note_file,
                        raw_text=note_file.read_text(encoding="utf-8"),
                        trace_id=source_intent_event.trace_id,
                        vault_root=vault_root,
                    )
                except Exception:
                    # A successful profile write must not trigger checkbox
                    # rollback because its derived object-store refresh failed.
                    pass
        return PanelRuntimeResult(
            intent=source_intent_event,
            actions=profile_action_results,
            emitted_events=[],
        )

    intent_payload = source_intent_event.payload.model_copy(update={"actions": actions})
    intent_event = source_intent_event.model_copy(update={"payload": intent_payload})
    decider_mode = get_panel_agent_decider()
    initial_state = PanelAgentState(
        trace_id=intent_event.trace_id,
        note=intent_event.payload.note,
        panel=intent_event.payload.panel,
        actions=list(actions),
        intent_event=intent_event,
        action_catalog=catalog,
        action_wiring=wiring,
        note_content=note_text,
        panel_hints=panel_hints,
        # The graph filters on this list too, so a repeatable action is left out of it.
        executed_action_ids=sorted(
            executed_ids - {action.id for action in actions if _is_repeatable(action)}
        ),
        policy_flags=policy_flags,
        vault_root=vault_root,
        producing_binding_id=producing_binding_id,
        decider_mode=decider_mode,
        converged_rerun=converged_rerun,
    )
    state = run_panel_graph(initial_state, decider_mode=decider_mode)

    # Admission belongs to the graph. A logged result may be its explicit
    # catalogue-authorized async owner handoff, or a refusal. Reuse one set
    # for direct and planner dispatch instead of interpreting status as policy.
    admitted_action_ids = {
        result.id for result in state.action_results
        if result.checked
        and not (result.details or {}).get("completed_effect")
        and (
            result.status == "triggered"
            or (result.details or {}).get("admitted_owner_handoff") is True
        )
    }
    actions_by_id = {action.id: action for action in state.actions}
    awaiting_receiver = any(
        result.id in admitted_action_ids and _has_receiver(result, actions_by_id.get(result.id))
        for result in state.action_results
    )

    pipeline_mode = get_panel_agent_pipeline()
    if pipeline_mode == "planner":
        planned_action_ids: list[str] = []
        for result in state.action_results:
            if result.id not in admitted_action_ids:
                continue
            if result.id not in planned_action_ids:
                planned_action_ids.append(result.id)
        if planned_action_ids:
            resolved_actions = [action for action in state.actions if action.id in planned_action_ids]
            state.panel_action_intent = PanelActionIntent(
                note=intent_event.payload.note,
                instruction=intent_event.payload.panel.instruction,
                actions=planned_action_ids,
                resolved_actions=resolved_actions,
                source="panel_agent",
            )

    emitted_events = list(state.emitted_events or [])
    existing_topics = {
        getattr(event, "event", None) or getattr(event, "event_type", None)
        for event in emitted_events
    }
    for action in intent_event.payload.actions:
        if not action.checked or action.id not in admitted_action_ids:
            continue
        mapping = getattr(action, "mapping", None)
        downstream = getattr(mapping, "downstream_event", None) if mapping is not None else None
        if not downstream or downstream in existing_topics:
            continue
        emitted_events.append(
            make_outbox_event(
                event=downstream,
                payload={
                    "note_uuid": intent_event.payload.note.uuid,
                    "note_path": intent_event.payload.note.path,
                    "action_id": action.id,
                    "params": dict(getattr(mapping, "params", {}) or {}),
                },
                trace_id=intent_event.trace_id,
                source="panel_agent.runtime",
                event_provenance=_configured_event_provenance(),
            )
        )
    if not emitted_events:
        for action in intent_event.payload.actions:
            if not action.checked or action.id not in admitted_action_ids:
                continue
            mapping = getattr(action, "mapping", None)
            downstream = getattr(mapping, "downstream_event", None) if mapping is not None else None
            if not downstream:
                continue
            emitted_events.append(
                make_outbox_event(
                    event=downstream,
                    payload={
                        "note_uuid": intent_event.payload.note.uuid,
                        "note_path": intent_event.payload.note.path,
                        "action_id": action.id,
                        "params": dict(getattr(mapping, "params", {}) or {}),
                    },
                    trace_id=intent_event.trace_id,
                    source="panel_agent.runtime",
                    event_provenance=_configured_event_provenance(),
                )
            )
    # Suppress duplicate no-match events when the instruction is unchanged (#1012).
    # Use the live file as the source of truth (ObjectStore may lag post-writeback).
    _instruction = intent_event.payload.panel.instruction or ""
    _note_file_for_dedup = _resolve_note_file(intent_event.payload.note.path, vault_root)
    _dedup_text = note_text
    if _note_file_for_dedup is not None:
        try:
            _dedup_text = _note_file_for_dedup.read_text(encoding="utf-8")
        except OSError:
            pass
    if _has_no_match_marker(_dedup_text, _instruction):
        emitted_events = [
            e for e in emitted_events
            if not (
                getattr(e, "event", None) == "panel.action.logged"
                and (getattr(e, "payload", {}) or {}).get("reason") == "no_actions_matched"
            )
        ]

    # Prepare above, source write below, acknowledgement last. A staged conflict
    # is a known refusal; receiptless CAS failures can have linearized already.
    try:
        source_receipt = _apply_note_writeback(
            state, note_text, vault_root, vault_uuid=vault_uuid,
            expected_version=expected_version,
            acknowledgement_pending=source_receipt_sink is not None,
        )
    except KnowledgeWriteConflict as exc:
        staged = exc.receipt is not None and exc.receipt.outcome == "conflict_staged"
        return _source_write_failed(
            state, intent_event, emitted_events, resolved_outbox,
            source_receipt=exc.receipt,
            source_state="not_applied" if staged else "unknown",
            source_failure="conflicted" if staged else "recovery_required",
        )
    except WritesBlockedError:
        return _source_write_failed(state, intent_event, emitted_events, resolved_outbox, source_failure="rejected")
    except Exception:
        return _source_write_failed(
            state, intent_event, emitted_events, resolved_outbox,
            source_state="unknown", source_failure="recovery_required",
        )

    acknowledgement_error = None
    try:
        # A dormant autonomous composition supplies existing GOV accountability
        # here, after HKA's receipt and before any notification/acknowledgement.
        # Human Panel/Canvas paths acquire no new mandatory token or callback.
        if source_receipt is not None and source_receipt_sink is not None:
            source_receipt_sink(source_receipt)
        if source_receipt is not None:
            done = [
                r.label for r in state.action_results
                if r.checked
                and r.status in {"triggered", "logged"}
                and (r.details or {}).get("reason") not in _FALLBACK_REASONS
                and not (r.id in actions_by_id and _is_repeatable(actions_by_id[r.id]))
            ]
            upsert_executed_ids(state.note.uuid, [stable_action_id(label) for label in done])
            note_file = _resolve_note_file(state.note.path, vault_root)
            if note_file is not None:
                _refresh_companion_hash(vault_uuid or state.note.uuid, note_file.read_text(encoding="utf-8"), vault_root, note_file)
        if pipeline_mode == "planner" and state.panel_action_intent is not None:
            plan_panel_actions(state.panel_action_intent, event_id=intent_event.event_id, trace_id=intent_event.trace_id)
        _write_db_outbox_events(emitted_events)
        acknowledgement_error = "authority_receipt_persistence_failed"
        _append_outbox_events(resolved_outbox, emitted_events)
        acknowledgement_error = None
        if state.log_entry:
            _persist_log(intent_event.payload.note, state.log_entry)
        commit_action_acknowledgements(state)
    except Exception:
        return PanelRuntimeResult(
            intent=intent_event, actions=state.action_results,
            source_receipt=source_receipt,
            source_state="committed" if source_receipt else "not_applied",
            source_failure="recovery_required", projection_state="rebuild_required",
            downstream_state="unknown",
            acknowledgement_error=acknowledgement_error,
        )

    return PanelRuntimeResult(
        intent=intent_event,
        actions=state.action_results,
        emitted_events=emitted_events,
        log_entry=state.log_entry,
        source_receipt=source_receipt,
        source_state="committed" if source_receipt else "not_applied",
        projection_state="pending" if source_receipt else "not_required",
        downstream_state="queued" if awaiting_receiver else "not_required",
    )


def _existing_panel_proposal_labels(markdown: str) -> set[str]:
    """Return the set of label texts already present as checkbox actions in the
    last panel block of ``markdown``. Used to decide which proposals are new and
    should trigger a fresh proposal receipt (#980).
    """
    lines = markdown.splitlines()
    panel_start = None
    panel_end = None
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx].strip().lower()
        if "%%" in line and "ai" in line:
            if panel_end is None:
                panel_end = idx
            else:
                panel_start = idx
                break
    if panel_end is None or panel_start is None:
        return set()
    panel_text = "\n".join(lines[panel_start : panel_end + 1])
    parsed = parse_panel(panel_text)
    return {action.text.strip() for action in parsed.actions if action.text.strip()}


def _write_proposals_to_panel(
    markdown: str,
    proposed_labels: list[tuple[str, str]],
    *,
    option_id_factory: Callable[[], str] | None = None,
) -> str:
    """Write proposed (unchecked) actions into the AI-åtgärder section of a panel.

    Finds the correct panel block and inserts proposals after existing checkboxes
    but before the panel end fence, ensuring they'll be parsed as actions on re-runs.
    """
    if not proposed_labels:
        return markdown

    # Preserve each original line ending. Inserting a checkbox inside the
    # governed panel must not normalize text outside it (including the final
    # newline), because callers may use that boundary as an integrity check.
    raw_lines = markdown.splitlines(keepends=True)

    def content(line: str) -> str:
        if line.endswith("\r\n"):
            return line[:-2]
        if line.endswith(("\n", "\r")):
            return line[:-1]
        return line

    lines = [content(line) for line in raw_lines]
    line_offsets = [0]
    for raw_line in raw_lines:
        line_offsets.append(line_offsets[-1] + len(raw_line))

    def line_ending(start: int = 0, end: int | None = None) -> str:
        for raw_line in raw_lines[start:end]:
            if raw_line.endswith("\r\n"):
                return "\r\n"
            if raw_line.endswith("\n"):
                return "\n"
            if raw_line.endswith("\r"):
                return "\r"
        return "\n"

    # Find the last panel block (by looking for start/end fences from end to start).
    # This handles multiple panels by choosing the last one.
    panel_start = None
    panel_end = None
    actions_section_start = None

    # Scan backwards to find panel end fence.
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx].strip().lower()
        if "%%" in line and "ai" in line:
            if panel_end is None:
                panel_end = idx
            else:
                panel_start = idx
                break

    if panel_end is not None and panel_start is not None:
        # Dedupe against the panel block being updated, not against all panels in the note.
        panel_text = "\n".join(lines[panel_start : panel_end + 1])
        parsed = parse_panel(panel_text)
        existing_ids = {action.action_id for action in parsed.actions if action.action_id}
        existing_labels = {action.text.strip() for action in parsed.actions if action.text.strip()}
    else:
        existing_ids = set()
        existing_labels = set()

    proposal_lines = []
    make_option_id = option_id_factory or new_option_id
    for action_id, label in proposed_labels:
        label_text = label.strip()
        stable_id = stable_action_id(label_text)
        if stable_id in existing_ids or label_text in existing_labels:
            continue
        # Mark governance-bearing proposals with a persistent marker so the
        # parser can re-surface them as `proposal_pending=True` on subsequent
        # passes. This prevents the LLM from auto-selecting an unchecked
        # proposed line on a later pass and bypassing the human gate (#979).
        option_id = make_option_id()
        proposal_lines.append(
            f"- [ ] {label_text} <!--ai:option_id={option_id}--> <!--ai:id={stable_id}--> <!--ai:proposed=979-->"
        )

    if not proposal_lines:
        return markdown

    if panel_end is None or panel_start is None:
        # Never append a loose authority-bearing checkbox. Establish the
        # smallest fenced Panel that the parser recognises instead.
        eol = line_ending()
        suffix = markdown
        if suffix and not suffix.endswith(("\n", "\r")):
            suffix += eol
        if suffix and not suffix.endswith(eol * 2):
            suffix += eol
        return suffix + eol.join(
            [
                "%% AI:Start %%%%",
                "## AI-instruktion",
                "",
                "## AI-åtgärder",
                *proposal_lines,
                "%% AI:End %%%%",
            ]
        )

    # Find the AI-åtgärder / AI-actions heading within the panel.
    # Look for common action section headings (Swedish and English variants).
    for idx in range(panel_start, panel_end):
        line = lines[idx].strip().lower()
        if "åtgärd" in line or "action" in line:
            # This is likely the actions section heading.
            # Find the first checkbox line after this heading to insert after them.
            actions_section_start = idx
            break

    if actions_section_start is None:
        # No actions section found; insert before panel end fence.
        insert_pos = panel_end
        eol = line_ending(panel_start, panel_end + 1)
        offset = line_offsets[insert_pos]
        insertion = eol.join(proposal_lines) + eol
        return markdown[:offset] + insertion + markdown[offset:]

    # Find the position to insert: after the last checkbox in the actions section,
    # before the next section heading or panel end fence.
    insert_pos = actions_section_start + 1
    for idx in range(actions_section_start + 1, panel_end):
        line = lines[idx].strip()
        if line.startswith("- ["):
            # This is a checkbox line; update insert position.
            insert_pos = idx + 1
        elif line.startswith("#") or "%%" in line:
            # Hit another section heading or fence; stop.
            break

    # Insert proposals at the determined position.
    eol = line_ending(panel_start, panel_end + 1)
    insertion = eol.join(proposal_lines) + eol
    offset = line_offsets[insert_pos]
    return markdown[:offset] + insertion + markdown[offset:]


def _apply_note_writeback(
    state: PanelAgentState,
    original_note_text: str,
    vault_root: Path | None,
    *,
    vault_uuid: str | None = None,
    expected_version: str | None = None,
    acknowledgement_pending: bool = False,
) -> WriteReceipt | None:
    """Remove executed checkboxes, write proposal suggestions, write receipts, and persist to vault file.

    This mirrors the writeback contract that ``handle_note_update`` applies in the
    non-watcher path, ensuring the documented panel contract (checkbox removal +
    AI status receipt block + proposal suggestions) is honoured for watcher/worker-driven execution.
    """
    executed_labels: list[str] = []
    proposed_labels: list[tuple[str, str]] = []  # (id, label) for proposed actions
    proposed_ids = set(state.proposed_action_ids or [])

    # Collect executed actions and proposed actions for writeback.
    executed_ids = set(state.executed_action_ids or [])
    for action in state.actions:
        if action.id in proposed_ids and not action.checked:
            # Proposed actions (injected catalog proposals) - write back as unchecked suggestions
            # Skip if this action was already executed in a previous run
            action_id_hash = stable_action_id(action.label)
            if action_id_hash not in executed_ids:
                proposed_labels.append((action.id, action.label))

    queued_labels: list[str] = []  # async actions (zone_move): queued, not yet executed
    recorded_labels: list[str] = []  # actions that nothing carries out: recorded only
    fallback_labels: list[tuple[str, str]] = []  # (label, reason) for logged-but-not-triggered actions

    # Reasons that represent execution failures or mismatches we want to surface
    # as bounded fallback receipts (#980). Any other "logged" outcome was handed over
    # as an event: it is queued when something receives that event (e.g. zone_move
    # through the action layer) and otherwise only recorded. Neither is executed.
    actions_by_id = {action.id: action for action in state.actions}
    for result in state.action_results:
        if result.checked and result.status in {"triggered", "logged"}:
            reason = str((result.details or {}).get("reason") or "")
            if result.status == "logged" and reason in _FALLBACK_REASONS:
                fallback_labels.append((result.label, _FALLBACK_TEXT.get(reason, reason)))
            elif result.status == "triggered":
                executed_labels.append(result.label)
            elif _has_receiver(result, actions_by_id.get(result.id)):
                queued_labels.append(result.label)
            else:
                recorded_labels.append(result.label)

    # Detect a no-match / no-op pass: this run produced no executed/queued/proposed
    # outcomes and the graph emitted a no_actions_matched signal. Surface a single
    # bounded receipt line so the human sees the decision in the AI status block.
    no_match_visible = (
        not executed_labels
        and not queued_labels
        and not recorded_labels
        and not proposed_labels
        and any(
            getattr(evt, "event", None) == "panel.action.logged"
            and (getattr(evt, "payload", {}) or {}).get("reason") == "no_actions_matched"
            for evt in (state.emitted_events or [])
        )
    )

    if (
        not executed_labels
        and not queued_labels
        and not recorded_labels
        and not proposed_labels
        and not fallback_labels
        and not no_match_visible
    ):
        return

    note_path_str = state.note.path

    note_file = _resolve_note_file(note_path_str, vault_root)
    if note_file is None:
        raise FileNotFoundError("Panel source note is unavailable")

    # Re-read current file content to pick up any concurrent changes (e.g. uuid healing).
    current_text, observed_version = read_note_text_with_version(note_file)
    expected_version = expected_version if expected_version is not None else observed_version

    # Suppress duplicate no-match receipt when instruction is unchanged (#1012).
    _instruction = state.panel.instruction or ""
    if no_match_visible and _has_no_match_marker(current_text, _instruction):
        no_match_visible = False

    # Filter fallback labels already visible in the current receipt block (#1012).
    fallback_labels = [
        (label, reason) for label, reason in fallback_labels
        if f"⚠️ {label} ({reason}," not in current_text
    ]

    # Early return if dedup eliminated all remaining work.
    if (
        not executed_labels
        and not queued_labels
        and not recorded_labels
        and not proposed_labels
        and not fallback_labels
        and not no_match_visible
    ):
        return

    # Annotate checkbox lines with ai:id so removal works correctly.
    annotated = annotate_action_ids(current_text)

    # Build the set of ai:id annotation IDs to remove, mapping from label -> stable hash.
    # Executed, queued and recorded-only checkboxes are all removed; only their receipt
    # text differs.
    ids_to_remove = {
        stable_action_id(label) for label in executed_labels + queued_labels + recorded_labels
    }

    updated = remove_actions_from_markdown(annotated, ids_to_remove)

    # Write back proposed (unchecked) actions as suggestions for user confirmation.
    # Only labels that were newly inserted should trigger a fresh proposal receipt
    # so reruns over an already-proposed panel stay idempotent (#980 + #979).
    newly_proposed_labels: list[str] = []
    if proposed_labels:
        before_len = len(updated)
        # Compute newly-added labels by diffing the file before/after the insert,
        # but the simpler signal is the dedupe inside _write_proposals_to_panel:
        # detect which labels were not already in the panel block.
        existing_panel_labels = _existing_panel_proposal_labels(updated)
        newly_proposed_labels = [
            label for _id, label in proposed_labels
            if label.strip() not in existing_panel_labels
        ]
        updated = _write_proposals_to_panel(updated, proposed_labels)
        del before_len

    # Build receipt lines.
    # zone_move actions are asynchronous: the Vault Action Layer is the authoritative
    # execution receipt.  Write "queued" here so the panel receipt never claims completion.
    # Proposal receipts (#980) surface proposal-generation outcomes without claiming
    # execution; no-match receipts surface the runtime no-op decision.
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    receipts = [f"\u2705 {label} ({now_str})" for label in executed_labels]
    receipts += [f"\u23f3 {label} (queued, {now_str})" for label in queued_labels]
    if acknowledgement_pending:
        # The operation's GOV/notification checkpoint follows this very source
        # write. Its diagnostic block cannot already claim queued or executed.
        receipts = [f"\u23f3 {label} (pending owner acknowledgement, {now_str})" for label in executed_labels + queued_labels]
    receipts += [recorded_only_receipt(label, now_str) for label in recorded_labels]
    # Proposal-offered receipts: visible suggestion line in AI status block.
    # Only emit for proposals that are newly inserted this pass; duplicate
    # proposals on rerun stay silent so receipt blocks remain bounded.
    receipts += [
        f"\U0001f4a1 F\u00f6rslag: {label} (v\u00e4ntar bekr\u00e4ftelse, {now_str})"
        for label in newly_proposed_labels
    ]
    # Fallback diagnostics: action was surfaced but did not execute.
    receipts += [
        f"\u26a0\ufe0f {label} ({reason}, {now_str})"
        for label, reason in fallback_labels
    ]
    # No-match / no-op receipt: one bounded line with an instruction-hash marker so
    # reruns over unchanged input are idempotent (#1012).
    if no_match_visible:
        _marker = _no_match_marker(state.panel.instruction or "")
        receipts.append(f"\u2139\ufe0f Inga \u00e5tg\u00e4rder matchade ({now_str}) {_marker}")

    # Find preferred insert position (after last panel fence).
    parsed = parse_panel(updated)
    preferred_index = None
    if parsed.spans:
        _, end = parsed.spans[-1]
        preferred_index = end + 1

    updated = write_receipts(updated, receipts, preferred_index=preferred_index)

    if vault_root is None:
        raise FileNotFoundError("Panel source vault is unavailable")
    source_receipt = write_note_from_absolute(
        note_file, updated, vault_root=vault_root, action="panel.writeback",
        expected_version=expected_version, writer_identity="panel_agent.runtime",
    )

    logger.info(
        "panel writeback applied note_path=%s removed=%d receipts=%d proposals=%d fallbacks=%d no_match=%s",
        note_file,
        len(ids_to_remove),
        len(receipts),
        len(proposed_labels),
        len(fallback_labels),
        no_match_visible,
    )
    return source_receipt


def _refresh_companion_hash(
    note_uuid: str,
    updated_text: str,
    vault_root: Path | None,
    note_file: Path,
) -> None:
    """Update the companion note's content_hash after writeback so it stays consistent."""
    if vault_root is None:
        return
    try:
        from app.services.companion_note import read_companion, write_companion
        from scripts.yaml_roundtrip import load_frontmatter

        frontmatter, body = load_frontmatter(updated_text)
        # Companions are keyed by the vault-native frontmatter uuid. After the
        # #3510 cutover the panel chain carries the canonical store id, which for
        # retained legacy rows differs from the vault uuid, so resolve the
        # companion from the note's own frontmatter first and only fall back to
        # the caller-supplied id.
        vault_uuid = ""
        if isinstance(frontmatter, dict):
            raw = frontmatter.get("uuid") or frontmatter.get("id") or ""
            vault_uuid = str(raw).strip()
            if vault_uuid.startswith("[[") and vault_uuid.endswith("]]"):
                vault_uuid = vault_uuid[2:-2].strip()
        companion = None
        for candidate in dict.fromkeys([vault_uuid, note_uuid]):
            if not candidate:
                continue
            companion = read_companion(vault_root, candidate)
            if companion is not None:
                break
        if companion is None:
            return
        # Canonicalize the same way ingest does (KERNEL-06, #2768 fix): strip both
        # the `%% AI:Start/End %%` fence and the `> [!info]- AI status` receipt
        # callout before hashing, so this post-writeback refresh converges on the
        # same content_hash ingest already stamped rather than re-diverging it with
        # a fresh receipt timestamp on every panel run.
        content = strip_ai_status_block(strip_ai_panels(body or updated_text)).strip()
        new_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if companion.content_hash == new_hash:
            return
        companion.content_hash = new_hash
        write_companion(vault_root, companion)
    except Exception:
        logger.debug("companion hash refresh failed note_uuid=%s", note_uuid, exc_info=True)
        raise


__all__ = ["execute_panel_intent", "PanelRuntimeResult"]
