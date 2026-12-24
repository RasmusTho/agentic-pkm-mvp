"""Meeting finalization: consolidate a closed session into vault artifacts
(CDLM-08, issue #4388).

Specified by `docs/CROSS_DEVICE_CAPTURE_AND_LIVE_MEETING/CONSOLIDATE_MEETING_ON_END.md`
and bound by INV-CDLM-5 (derived material never self-promotes), INV-CDLM-6
(user notes never merged into machine output; finalization is a derived
writer under the CDLM-07 guard), and INV-CDLM-9 (a reader can never mistake a
gapped transcript for a complete one).

What happens at finalize time:

1. The session's ledger completeness state is snapshotted into a stable
   identity (`state_sha256` over the admitted `(seq, hash)` set, the missing
   list, and the declared count). Finalization is idempotent per
   `(session_id, state_sha256)`: an unchanged ledger replays the existing
   durable receipt and creates nothing.
2. Three artifacts materialize **create-once** into the Sources zone through
   the governed write seam (`app.knowledge.write_ops.write_note_relative`,
   WriteGuard-gated at the port): the consolidated transcript, the final
   derived analysis (draft-zone standing, full provenance frontmatter —
   promotion to canonical knowledge stays a human act via the trust path),
   and the user-notes artifact (verbatim bytes, human provenance, never
   merged into derived output). Paths carry the state identity prefix, so a
   post-close reconciliation *creates new versions* under the Sources-zone
   re-derivation rule and never rewrites an existing note.
3. Finalization registers its own receipt block through the CDLM-07 guard as
   a derived writer (`heimdal-meeting-finalization` / role `finalization`) —
   its block writes pass the same seam every writer passes, and the guard is
   what makes it structurally unable to touch user-note content beyond
   reading it verbatim out of the registry.
4. The completeness receipt `{session_id, complete|needs_attention,
   missing_seqs, artifact refs, finalized_at}` is durable, and its outbox
   event (`heimdal.meeting.finalized`) commits **before** the receipt row
   that is the finalized acknowledgement — the CDLM-01 ack-ordering family.
5. A late admission after close re-derives and re-finalizes: the new receipt
   carries lineage to the superseded state (old artifacts remain on disk,
   named in the new receipt's `supersedes`).

The vault root is resolved from ``HEIMDAL_MEETING_VAULT_ROOT``; when it is
not configured, finalization reports a named ``skipped`` outcome instead of
guessing a vault — the close itself remains ledger truth, and the skip is
honest and loud.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import yaml

from app.events.schema import make_outbox_event
from app.events.provenance import EventProvenance
from app.events.types import HEIMDAL_MEETING_FINALIZED
from app.heimdal import meeting_blocks, meeting_ledger, meeting_projection
from app.heimdal._backend import resolve_heimdal_backend
from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
from app.instance.context_bound_write import require_effect_locator
from app.instance.scalar_binding_runtime import resolve_scalar_binding_runtime
from app.knowledge.write_ops import create_candidate_note_once
from app.outbox.events import INDEX_OUTBOX_PATH
from app.services import outbox as outbox_service
from app.vault.path_overlap import assert_targets_do_not_overlap_capture_note
from app.vault.paths import get_vault_sources_dir_rel

logger = logging.getLogger(__name__)


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)

_RECEIPT_TABLE = "heimdal_meeting_finalization_receipt"
_MIGRATION_HINT = (
    "heimdal meeting-finalization schema is migration-owned: run 'alembic upgrade head' "
    "against this database. See "
    "app/alembic/versions/f8a05a9b0001_mvr05a_residual_binding_keys.py."
)

_FINALIZATION_PATH_ENV = "HEIMDAL_MEETING_FINALIZATION_PATH"
_VAULT_ROOT_ENV = "HEIMDAL_MEETING_VAULT_ROOT"
_EVENT_SOURCE = "heimdal.meeting.finalization"
FINALIZATION_WRITE_ACTION = "heimdal.meeting_finalization.write"
FINALIZATION_WRITE_CLASS = "durable_effect"

# Path-safe charset for the session's directory component. Session ids are
# client-minted opaque strings (CDLM-02); one that is not path-safe is mapped
# to a deterministic digest slug instead of ever reaching path construction —
# no dot-segment or separator a client mints can move an artifact outside the
# Meetings zone.
_SAFE_SESSION_COMPONENT = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _session_path_component(session_id: str) -> str:
    if _SAFE_SESSION_COMPONENT.fullmatch(session_id) and session_id not in {".", ".."} and ".." not in session_id:
        return session_id
    return "sess-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]

# Settings-resolved default per MIMER_CLIENT_CONTRACT §5 — writers must not
# hardcode displayed names beyond the default relative root convention.
MEETINGS_DIR_DEFAULT = "Sources/Meetings"
_MEETINGS_DIR_ENV = "HEIMDAL_MEETINGS_DIR_REL"

FINALIZATION_WRITER = meeting_blocks.WriterIdentity(
    kind=meeting_blocks.WRITER_DERIVED,
    engine="heimdal-meeting-finalization",
    role="finalization",
)


class MeetingFinalizationSchemaMissingError(RuntimeError):
    """Postgres backend selected but the receipt table is absent (fail loud)."""


class MeetingFinalizationError(RuntimeError):
    """Finalization could not complete; nothing was acknowledged as finalized."""


@dataclass(frozen=True)
class FinalizationReceipt:
    """One durable finalization receipt — the finalized acknowledgement."""

    session_id: str
    state_sha256: str
    complete: bool
    missing_seqs: List[int]
    artifact_refs: Dict[str, str]
    supersedes: Optional[str]
    finalized_at: datetime
    vault_binding_id: str = COMPATIBILITY_BINDING_ID


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def meetings_dir_rel(vault_root: Path | None = None) -> str:
    configured = (os.environ.get(_MEETINGS_DIR_ENV) or "").strip()
    if configured:
        return configured
    if vault_root is not None:
        return f"{get_vault_sources_dir_rel(vault_root)}/Meetings"
    return MEETINGS_DIR_DEFAULT


def configured_meeting_vault_root() -> Optional[Path]:
    """The configured ``HEIMDAL_MEETING_VAULT_ROOT`` finalization target, if any.

    Named for what it is -- this channel's meeting-finalization target, not the
    process-selected vault -- so route seals can prove it against the binding.
    """

    return resolve_vault_root()


def resolve_vault_root() -> Optional[Path]:
    """Resolve the finalization vault root, or None when unconfigured.

    Unconfigured is a named, honest skip — never a guessed path.
    """
    raw = (os.environ.get(_VAULT_ROOT_ENV) or "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise MeetingFinalizationError(
            f"{_VAULT_ROOT_ENV}={raw!r} is not an existing directory; refusing to "
            "materialize meeting artifacts into a guessed vault."
        )
    return root


# ---------------------------------------------------------------------------
# Receipt store (sqlite dev/test lane + migration-owned pg)
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {_RECEIPT_TABLE} (
    vault_binding_id TEXT NOT NULL DEFAULT '{COMPATIBILITY_BINDING_ID}',
    session_id TEXT NOT NULL,
    state_sha256 TEXT NOT NULL,
    complete INTEGER NOT NULL,
    missing_seqs TEXT NOT NULL DEFAULT '[]',
    artifact_refs TEXT NOT NULL DEFAULT '{{}}',
    supersedes TEXT,
    finalized_at TEXT NOT NULL,
    PRIMARY KEY (vault_binding_id, session_id, state_sha256)
);
"""

_process_tmp_lock = threading.Lock()
_process_tmp_path: Optional[str] = None


def _sqlite_path() -> str:
    env_path = (os.environ.get(_FINALIZATION_PATH_ENV) or "").strip()
    if env_path:
        return env_path
    global _process_tmp_path
    with _process_tmp_lock:
        if _process_tmp_path is None:
            fd, path = tempfile.mkstemp(
                prefix="heimdal-meeting-finalization-", suffix=".sqlite3"
            )
            os.close(fd)
            _process_tmp_path = path
        return _process_tmp_path


class _SqliteReceiptStore:
    def __init__(self, path: str) -> None:
        self._path = path
        with self._connect() as conn:
            conn.executescript(_SQLITE_SCHEMA)
            columns = conn.execute(f"PRAGMA table_info({_RECEIPT_TABLE})").fetchall()
            primary_key = [
                row[1] for row in sorted(columns, key=lambda item: item[5]) if row[5]
            ]
            if primary_key != ["vault_binding_id", "session_id", "state_sha256"]:
                raise MeetingFinalizationSchemaMissingError(
                    "SQLite meeting-finalization receipts predate the binding key; "
                    "move the dev/test receipt aside and retry"
                )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def get(
        self, vault_binding_id: str, session_id: str, state_sha256: str
    ) -> Optional[FinalizationReceipt]:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT session_id, state_sha256, complete, missing_seqs, artifact_refs, "
                f"supersedes, finalized_at, vault_binding_id FROM {_RECEIPT_TABLE} "
                "WHERE vault_binding_id = ? AND session_id = ? AND state_sha256 = ?",
                (vault_binding_id, session_id, state_sha256),
            ).fetchone()
        return self._from_row(row) if row else None

    def latest(self, vault_binding_id: str, session_id: str) -> Optional[FinalizationReceipt]:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT session_id, state_sha256, complete, missing_seqs, artifact_refs, "
                f"supersedes, finalized_at, vault_binding_id FROM {_RECEIPT_TABLE} "
                "WHERE vault_binding_id = ? AND session_id = ? ORDER BY rowid DESC LIMIT 1",
                (vault_binding_id, session_id),
            ).fetchone()
        return self._from_row(row) if row else None

    def insert(self, receipt: FinalizationReceipt) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {_RECEIPT_TABLE} "
                "(vault_binding_id, session_id, state_sha256, complete, missing_seqs, "
                "artifact_refs, supersedes, finalized_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    receipt.vault_binding_id,
                    receipt.session_id,
                    receipt.state_sha256,
                    1 if receipt.complete else 0,
                    json.dumps(receipt.missing_seqs),
                    json.dumps(receipt.artifact_refs),
                    receipt.supersedes,
                    _iso(receipt.finalized_at),
                ),
            )
            return cur.rowcount == 1

    @staticmethod
    def _from_row(row: tuple) -> FinalizationReceipt:
        return FinalizationReceipt(
            session_id=row[0],
            state_sha256=row[1],
            complete=bool(row[2]),
            missing_seqs=json.loads(row[3] or "[]"),
            artifact_refs=json.loads(row[4] or "{}"),
            supersedes=row[5],
            finalized_at=_parse_ts(row[6]),
            vault_binding_id=row[7],
        )


def _pg_connect() -> Any:
    import psycopg

    from app.db.dsn import resolve_dsn

    url = os.environ.get("DATABASE_URL") or os.environ.get("DB_DSN")
    if not url:
        raise RuntimeError("DATABASE_URL or DB_DSN not set")
    return psycopg.connect(resolve_dsn(url), autocommit=True)


def _schema_autocreate_enabled() -> bool:
    return (os.environ.get("STORE_SCHEMA_AUTOCREATE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


_PG_AUTOCREATE_DDL = f"""
CREATE TABLE IF NOT EXISTS {_RECEIPT_TABLE} (
    session_id TEXT NOT NULL,
    state_sha256 TEXT NOT NULL,
    complete BOOLEAN NOT NULL,
    missing_seqs JSONB NOT NULL DEFAULT '[]'::jsonb,
    artifact_refs JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    supersedes TEXT,
    finalized_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    vault_binding_id TEXT NOT NULL DEFAULT '{COMPATIBILITY_BINDING_ID}',
    PRIMARY KEY (vault_binding_id, session_id, state_sha256)
);
"""


class _PgReceiptStore:
    def __init__(self, *, connection: Any = None) -> None:
        self._connection = connection
        with self._connect() as conn:
            if _schema_autocreate_enabled():
                conn.cursor().execute(_PG_AUTOCREATE_DDL)
            else:
                cur = conn.cursor()
                cur.execute("SELECT to_regclass(%s)", (_RECEIPT_TABLE,))
                row = cur.fetchone()
                if not (row and row[0]):
                    raise MeetingFinalizationSchemaMissingError(
                        f"Missing table '{_RECEIPT_TABLE}'. {_MIGRATION_HINT}"
                    )
                cur.execute(
                    """
                    SELECT EXISTS (
                             SELECT 1 FROM pg_attribute
                              WHERE attrelid=%s::regclass AND attname='vault_binding_id'
                                AND attnotnull AND attnum>0 AND NOT attisdropped
                           ),
                           (
                             SELECT array_agg(a.attname ORDER BY k.ordinality)
                               FROM pg_constraint c
                               JOIN unnest(c.conkey) WITH ORDINALITY k(attnum, ordinality) ON true
                               JOIN pg_attribute a
                                 ON a.attrelid=c.conrelid AND a.attnum=k.attnum
                              WHERE c.conrelid=%s::regclass AND c.contype='p'
                           )
                    """,
                    (_RECEIPT_TABLE, _RECEIPT_TABLE),
                )
                shape = cur.fetchone()
                if not shape or not shape[0] or list(shape[1] or []) != [
                    "vault_binding_id",
                    "session_id",
                    "state_sha256",
                ]:
                    raise MeetingFinalizationSchemaMissingError(
                        f"Stale binding key on '{_RECEIPT_TABLE}'. {_MIGRATION_HINT}"
                    )
    @contextmanager
    def _connect(self) -> Iterator[Any]:
        if self._connection is not None:
            yield self._connection
        else:
            with _pg_connect() as conn:
                yield conn

    def get(
        self, vault_binding_id: str, session_id: str, state_sha256: str
    ) -> Optional[FinalizationReceipt]:
        return self._one(
            "WHERE vault_binding_id = %s AND session_id = %s AND state_sha256 = %s",
            (vault_binding_id, session_id, state_sha256),
        )

    def latest(self, vault_binding_id: str, session_id: str) -> Optional[FinalizationReceipt]:
        return self._one(
            "WHERE vault_binding_id = %s AND session_id = %s "
            "ORDER BY finalized_at DESC, state_sha256 DESC LIMIT 1",
            (vault_binding_id, session_id),
        )

    def _one(self, clause: str, params: tuple) -> Optional[FinalizationReceipt]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT session_id, state_sha256, complete, missing_seqs, artifact_refs, "
                f"supersedes, finalized_at, vault_binding_id FROM {_RECEIPT_TABLE} {clause}",
                params,
            )
            row = cur.fetchone()
            return self._from_row(row) if row else None

    def insert(self, receipt: FinalizationReceipt) -> bool:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"INSERT INTO {_RECEIPT_TABLE} "
                "(vault_binding_id, session_id, state_sha256, complete, missing_seqs, "
                "artifact_refs, supersedes, finalized_at) "
                "VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s) "
                "ON CONFLICT (vault_binding_id, session_id, state_sha256) DO NOTHING",
                (
                    receipt.vault_binding_id,
                    receipt.session_id,
                    receipt.state_sha256,
                    receipt.complete,
                    json.dumps(receipt.missing_seqs),
                    json.dumps(receipt.artifact_refs),
                    receipt.supersedes,
                    receipt.finalized_at,
                ),
            )
            return cur.rowcount == 1

    @staticmethod
    def _from_row(row: tuple) -> FinalizationReceipt:
        def _as_obj(value: Any, default: Any) -> Any:
            if isinstance(value, (dict, list)):
                return value
            return json.loads(value) if value else default

        return FinalizationReceipt(
            session_id=row[0],
            state_sha256=row[1],
            complete=bool(row[2]),
            missing_seqs=_as_obj(row[3], []),
            artifact_refs=_as_obj(row[4], {}),
            supersedes=row[5],
            finalized_at=_parse_ts(row[6]),
            vault_binding_id=row[7],
        )


def _backend() -> "_SqliteReceiptStore | _PgReceiptStore":
    if resolve_heimdal_backend() == "pg":
        return _PgReceiptStore()
    return _SqliteReceiptStore(_sqlite_path())


# ---------------------------------------------------------------------------
# State identity + artifact rendering
# ---------------------------------------------------------------------------


def _state_identity(
    report: Dict[str, Any], projection: Dict[str, Any], *,
    audio_sources: List[Dict[str, Any]] | None = None,
) -> str:
    """Identity of the state a finalization's artifact bytes derive from.

    The ledger set alone is not enough: a failed ASR derivation later healed
    by a resend changes the rendered transcript and analysis without changing
    the ledger, and finalization must supersede rather than replay stale
    "derivation failed" artifacts forever. So the identity covers the ledger
    completeness state AND each segment's derivation outcome.
    """
    derivations = []
    for row in projection["transcript"]:
        kind = row.get("kind")
        if kind == "segment":
            derivations.append(
                (row["seq"], "ok", hashlib.sha256(row["text"].encode("utf-8")).hexdigest())
            )
        elif kind in ("needs_attention", "pending"):
            derivations.append((row["seq"], kind, ""))
    state = {
        "segments": sorted(
            (seg["seq"], seg["content_sha256"]) for seg in report["segments"]
        ),
        "missing": report["missing"],
        "final_seq_count": report["final_seq_count"],
        "derivations": derivations,
    }
    if audio_sources is not None:
        state["audio_sources"] = audio_sources
        state["session_id"] = report["session_id"]
    canonical = json.dumps(state, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _frontmatter(data: Dict[str, Any]) -> str:
    return "---\n" + yaml.safe_dump(data, sort_keys=True, allow_unicode=True) + "---\n"


def _completeness_fields(
    report: Dict[str, Any], state_sha256: str, supersedes: Optional[str]
) -> Dict[str, Any]:
    return {
        "session_id": report["session_id"],
        "completeness": "complete" if report["complete"] else "needs_attention",
        "missing_seqs": report["missing"],
        "finalization_state": state_sha256,
        "supersedes": supersedes,
    }


def _render_transcript(
    projection: Dict[str, Any], state_sha256: str, supersedes: Optional[str],
    *, audio_sources: List[Dict[str, Any]] | None = None,
) -> str:
    front = {
        "artifact_class": "meeting_transcript",
        "zone": "sources",
        "note_class": "create-once",
        **_completeness_fields(projection, state_sha256, supersedes),
        "provenance": {
            "kind": "derived",
            "materialized_by": "heimdal-meeting-finalization",
        },
    }
    if audio_sources is not None:
        front["provenance"]["audio_sources"] = audio_sources
    else:
        front["provenance"]["engine"] = "app.media.transcribe.run_asr"
        front["provenance"]["written_at"] = _iso(_utcnow())
    lines: List[str] = [f"# Meeting transcript — {projection['session_id']}", ""]
    if not projection["complete"]:
        lines.append(
            f"> **Needs attention:** missing sequence numbers {projection['missing']} — "
            "this transcript has gaps and must not be read as complete."
        )
        lines.append("")
    for row in projection["transcript"]:
        if row["kind"] == "segment":
            lines.append(f"**[{row['seq']}]** {row['text']}")
        elif row["kind"] == "gap":
            lines.append(f"**[{row['seq']}]** _[missing segment]_")
        elif row["kind"] == "gap_run":
            lines.append(
                f"**[{row['from']}–{row['to']}]** _[{row['count']} missing segments]_"
            )
        elif row["kind"] == "needs_attention":
            if audio_sources is not None:
                # Provider diagnostics can change across failed retries of
                # the same audio. Only the durable outcome belongs here.
                lines.append(f"**[{row['seq']}]** _[transcript segment unavailable]_")
            else:
                lines.append(f"**[{row['seq']}]** _[derivation failed: {row['error']}]_")
        else:
            lines.append(f"**[{row['seq']}]** _[not yet derived]_")
        lines.append("")
    return _frontmatter(front) + "\n".join(lines).rstrip() + "\n"


def _render_analysis(
    projection: Dict[str, Any], state_sha256: str, supersedes: Optional[str]
) -> str:
    analysis = projection["analysis"]
    front = {
        "artifact_class": "meeting_analysis",
        "zone": "sources",
        "note_class": "create-once",
        "standing": "draft",
        "promotion": "human-only (trust path); this note never self-promotes",
        **_completeness_fields(projection, state_sha256, supersedes),
        "template_id": analysis["template_id"],
        "analysis_revision": analysis["revision"],
        "derived_from": analysis["derived_from"],
        "provenance": {
            "kind": "derived",
            **analysis["engine"],
            "materialized_by": "heimdal-meeting-finalization",
            "written_at": _iso(_utcnow()),
        },
    }
    lines: List[str] = [f"# Meeting analysis — {projection['session_id']}", ""]
    if not projection["complete"]:
        lines.append(
            f"> **Needs attention:** derived over an incomplete segment set; missing "
            f"{projection['missing']}."
        )
        lines.append("")
    for block in analysis["blocks"]:
        title = block["block_type"].replace("_", " ").title()
        lines.append(f"## {title}")
        content = block["content"]
        if isinstance(content, list):
            lines.extend(f"- {item}" for item in content) if content else lines.append("_none_")
        else:
            lines.append(str(content) if content else "_none_")
        lines.append("")
    return _frontmatter(front) + "\n".join(lines).rstrip() + "\n"


def _render_user_notes(
    projection: Dict[str, Any],
    notes: List[meeting_blocks.MeetingBlock],
    state_sha256: str,
    supersedes: Optional[str],
) -> str:
    front = {
        "artifact_class": "meeting_user_notes",
        "zone": "sources",
        "note_class": "create-once",
        **_completeness_fields(projection, state_sha256, supersedes),
        "provenance": {
            "kind": "human",
            "authored_by": "user (structural editor identity per block history)",
            "materialized_by": "heimdal-meeting-finalization",
            "written_at": _iso(_utcnow()),
        },
        "note_blocks": [
            {
                "block_id": note.block_id,
                "revision": note.revision,
                "editor_identity": (note.provenance or {}).get("editor_identity", ""),
            }
            for note in notes
        ],
    }
    lines: List[str] = [f"# Meeting notes (human-authored) — {projection['session_id']}", ""]
    for note in notes:
        # Verbatim bytes, fenced by nothing that could alter them: the content
        # is emitted exactly as stored, one block after another in position
        # order, never interleaved with derived text.
        lines.append(f"<!-- user_note {note.block_id} revision {note.revision} -->")
        lines.append(note.content)
        lines.append("")
    # No rstrip: the last note's trailing whitespace and blank lines are part
    # of its verbatim bytes. Each block is bounded by its marker comment and a
    # single separating newline, never altered.
    return _frontmatter(front) + "\n".join(lines)


# ---------------------------------------------------------------------------
# Event emission (ack-ordering family)
# ---------------------------------------------------------------------------


def _resolve_outbox_path() -> Path:
    env_path = os.getenv("INDEX_OUTBOX_PATH")
    if env_path:
        return Path(env_path)
    return Path(INDEX_OUTBOX_PATH)


def _emit_finalized_event(
    payload: Dict[str, Any], *, trace_id: str, vault_binding_id: str, connection: Any = None
) -> bool:
    evt = make_outbox_event(
        event=HEIMDAL_MEETING_FINALIZED,
        source=_EVENT_SOURCE,
        payload=payload,
        trace_id=trace_id,
        event_provenance=_configured_event_provenance(),
    )
    emitted = False
    if connection is None:
        try:
            emitted = outbox_service.append_jsonl_outbox_event(
                _resolve_outbox_path(), evt, default_source=_EVENT_SOURCE
            )
        except Exception as exc:
            logger.warning("meeting finalized event jsonl write failed: %s", exc)
    # Ask the outbox policy whether a self-owned write will actually connect,
    # instead of re-deriving that from STORE_BACKEND/DATABASE_URL here (#4214
    # D1). The local predicate was narrower than the connection's own resolver,
    # and since the memory-mode skip branch landed a skipped write returns
    # normally — which would make the `emitted = True` below report a finalized
    # acknowledgement for an event no sink took.
    if connection is not None or not outbox_service.self_owned_write_would_skip():
        outbox_evt = outbox_service.coerce_outbox_event(evt, default_source=_EVENT_SOURCE)
        if outbox_evt is not None:
            try:
                outbox_service.write_outbox_event(
                    outbox_evt,
                    conn=connection,
                    idempotency_key=outbox_service.derive_idempotency_key(
                        outbox_evt.event,
                        str(payload.get("session_id", "")),
                        str(payload.get("finalization_state", "")),
                    ),
                    vault_binding_id=vault_binding_id,
                    producer="heimdal.meeting.finalized",
                )
                emitted = True
            except Exception as exc:
                logger.warning("meeting finalized event db outbox write failed: %s", exc)
    return emitted


def _resolve_binding_id(
    *, vault_binding_id: str | None = None, vault_root: Path | None = None
) -> str:
    requested = (vault_binding_id or "").strip()
    runtime = resolve_scalar_binding_runtime(
        requested_binding_id=requested or None,
        vault_root=vault_root,
    )
    if runtime is not None:
        return runtime.vault_binding_id
    if vault_binding_id is None:
        return COMPATIBILITY_BINDING_ID
    if not requested:
        raise MeetingFinalizationError("vault_binding_id must be a non-empty string")
    return requested


@contextmanager
def _serialize_desktop_finalization(session_id: str) -> Iterator[Any]:
    """Keep the live snapshot and receipt publication in one writer window."""
    if resolve_heimdal_backend() == "pg":
        with _pg_connect() as conn, conn.transaction():
            row = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext('heimdal.finalize:' || %s))",
                (session_id,),
            ).fetchone()
            if not row or not row[0]:
                raise MeetingFinalizationError("desktop finalization is already in progress")
            yield conn
    else:
        path = Path(_sqlite_path()).resolve().with_suffix(".desktop-finalization.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise MeetingFinalizationError("desktop finalization is already in progress") from exc
            yield None
        finally:
            os.close(fd)


def _desktop_snapshot(session_id: str) -> tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    report = meeting_ledger.build_gap_report(session_id)
    projection = meeting_projection.build_projection(session_id, gap_report=report)
    underived = {
        row["seq"] for row in projection["transcript"]
        if row["kind"] in ("pending", "needs_attention")
    }
    projection["missing"] = sorted(set(projection["missing"]) | underived)
    projection["complete"] = bool(projection["complete"] and not underived)
    audio_sources = [
        {
            "sequence": segment["seq"],
            "admission_receipt_id": segment["receipt_id"],
            "content_sha256": segment["content_sha256"],
        }
        for segment in report["segments"]
    ]
    return projection, audio_sources, _state_identity(report, projection, audio_sources=audio_sources)


def _desktop_transcript_path(session_id: str, state_sha256: str, vault_root: Path) -> str:
    directory = "desktop-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return (
        f"{meetings_dir_rel(vault_root)}/{directory}"
        f"/transcript-{state_sha256}.md"
    )


def prepare_desktop_finalization(
    session_id: str, *, desktop_device_id: str, vault_root: Path
) -> str:
    """Read the exact transcript locator a controller must authorize before writing."""
    session = meeting_ledger.get_meeting_session(session_id)
    if (
        session is None or not session.closed or session.ingress_source != meeting_ledger.SOURCE_DESKTOP
        or session.device_id != desktop_device_id
    ):
        raise MeetingFinalizationError("desktop finalization requires its closed, owned session")
    session_id = session.session_id
    _, _, state_sha256 = _desktop_snapshot(session_id)
    return _desktop_transcript_path(session_id, state_sha256, vault_root)


# ---------------------------------------------------------------------------
# The finalization
# ---------------------------------------------------------------------------


def finalize_session(
    session_id: str,
    *,
    trace_id: str = "",
    vault_binding_id: str | None = None,
    desktop_device_id: str | None = None,
) -> Dict[str, Any]:
    """Finalize one closed session; idempotent per ledger completeness state.

    Returns a status dict: ``{"status": "finalized"|"replayed"|"skipped",
    "receipt": {...}}``. Raises :class:`MeetingFinalizationError` when the
    session is unknown or not closed, when the vault root is misconfigured,
    or when the event commit fails (nothing acknowledged as finalized).
    """
    session = meeting_ledger.get_meeting_session(session_id)
    if session is None:
        raise MeetingFinalizationError(f"session {session_id!r} is not in the ledger")
    if not session.closed:
        raise MeetingFinalizationError(
            f"session {session_id!r} is not closed; finalization runs on close"
        )
    desktop = session.ingress_source == meeting_ledger.SOURCE_DESKTOP
    if desktop and (desktop_device_id != session.device_id or not vault_binding_id):
        raise MeetingFinalizationError("desktop finalization requires its owner and an explicit binding")
    if desktop:
        session_id = session.session_id

    vault_root = resolve_vault_root()
    if vault_root is None:
        logger.warning(
            "meeting finalization skipped session=%s: %s is not configured",
            session_id,
            _VAULT_ROOT_ENV,
        )
        return {
            "status": "skipped",
            "reason": "vault_root_unconfigured",
            "session_id": session_id,
        }

    resolved_binding_id = _resolve_binding_id(
        vault_binding_id=vault_binding_id,
        vault_root=vault_root,
    )
    if desktop and resolved_binding_id != vault_binding_id:
        raise MeetingFinalizationError("desktop finalization binding must match the admitted effect")

    writer_window = _serialize_desktop_finalization(session_id) if desktop else nullcontext()
    with writer_window as connection:
        result = _publish_finalization(
            session_id, trace_id, resolved_binding_id, vault_root,
            desktop=desktop, connection=connection,
        )
    # Background and exception-isolated: assess-and-mark only (#6791). It runs after the writer
    # window, so the receipt is committed and no finalization lock is held.
    try:
        from app.retention.meeting_trigger import schedule_meeting_retention

        schedule_meeting_retention(session_id, result["receipt"])
    except Exception:  # noqa: BLE001 - the receipt is durable; retention never unmakes it.
        logger.warning("meeting retention was not scheduled", exc_info=True)
    return result


def _publish_finalization(
    session_id: str, trace_id: str, resolved_binding_id: str, vault_root: Path, *,
    desktop: bool, connection: Any = None,
) -> Dict[str, Any]:
    audio_sources = None
    if desktop:
        projection, audio_sources, state_sha256 = _desktop_snapshot(session_id)
        artifact_refs = {"transcript": _desktop_transcript_path(session_id, state_sha256, vault_root)}
        require_effect_locator(
            vault_root, artifact_refs["transcript"], required=True,
            action=FINALIZATION_WRITE_ACTION, write_class=FINALIZATION_WRITE_CLASS,
        )
        finalized_coverage = projection
    else:
        projection = meeting_projection.build_projection(session_id)
        report = meeting_ledger.build_gap_report(session_id)
        state_sha256 = _state_identity(report, projection)
        finalized_coverage = report
        base = f"{meetings_dir_rel(vault_root)}/{_session_path_component(session_id)}"
        short = state_sha256[:8]
        artifact_refs = {
            "transcript": f"{base}/transcript-{short}.md",
            "analysis": f"{base}/analysis-{short}.md",
            "user_notes": f"{base}/user-notes-{short}.md",
        }

    short = state_sha256 if desktop else state_sha256[:8]
    try:
        assert_targets_do_not_overlap_capture_note(
            list(artifact_refs.values()),
            vault_root=vault_root,
        )
    except Exception as exc:  # noqa: BLE001 - no receipt backend before boundary proof
        raise MeetingFinalizationError(
            f"meeting artifact targets are unresolved or overlap the capture note: {exc}"
        ) from exc

    store = _backend() if connection is None else _PgReceiptStore(connection=connection)
    existing = store.get(resolved_binding_id, session_id, state_sha256)
    if existing is not None:
        return {"status": "replayed", "receipt": _receipt_dict(existing)}

    previous = store.latest(resolved_binding_id, session_id)
    supersedes = previous.state_sha256 if previous else None

    contents = {
        "transcript": _render_transcript(
            projection, state_sha256, supersedes, audio_sources=audio_sources
        ),
    }
    if not desktop:
        notes = [
            block
            for block in meeting_blocks.blocks_for_session(session_id)
            if block.block_type == meeting_blocks.TYPE_USER_NOTE and not block.retired
        ]
        contents["analysis"] = _render_analysis(projection, state_sha256, supersedes)
        contents["user_notes"] = _render_user_notes(projection, notes, state_sha256, supersedes)

    # Create-once, atomically: `create_candidate_note_once` opens the target
    # with O_EXCL, so an already-existing artifact at the deterministic path
    # for this exact state is preserved untouched (this finalization's durable
    # replay result) even under concurrent triggers — never rewritten, never
    # raced. Its path validation also rejects any dot-segment outright,
    # defense in depth under the sanitized session component above.
    for name, rel_path in artifact_refs.items():
        result = create_candidate_note_once(
            rel_path,
            contents[name],
            vault_root=vault_root,
            action=FINALIZATION_WRITE_ACTION,
            bound_write_class=FINALIZATION_WRITE_CLASS if desktop else None,
        )
        if result not in ("written", "already_exists"):
            raise MeetingFinalizationError(
                f"artifact {name} could not be materialized at {rel_path!r}: {result!r}"
            )

    if not desktop:
        # CDLM-07 guards legacy derived blocks from touching user notes.
        guard_outcome = meeting_blocks.apply_block_write(
            session_id=session_id,
            writer=FINALIZATION_WRITER,
            action=meeting_blocks.ACTION_CREATE,
            block_id=f"{session_id}:finalization:{short}",
            block_type=meeting_blocks.TYPE_DERIVED_PROJECTION,
            content=json.dumps(
                {"state": state_sha256, "artifact_refs": artifact_refs}, sort_keys=True
            ),
            position=2_000_000,
            provenance_extra={"finalization_state": state_sha256},
        )
        if not guard_outcome.allowed:
            raise MeetingFinalizationError(
                f"finalization block registration refused: {guard_outcome.reason}"
            )

    finalized_at = _utcnow()
    if desktop and previous is not None:
        finalized_at = max(finalized_at, previous.finalized_at + timedelta(microseconds=1))
    receipt = FinalizationReceipt(
        session_id=session_id,
        state_sha256=state_sha256,
        complete=bool(finalized_coverage["complete"]),
        missing_seqs=list(finalized_coverage["missing"]),
        artifact_refs=artifact_refs,
        supersedes=supersedes,
        finalized_at=finalized_at,
        vault_binding_id=resolved_binding_id,
    )

    # Ack ordering: the outbox event commits BEFORE the receipt row that is
    # the finalized acknowledgement. A failed event commit acknowledges
    # nothing; artifacts already on disk are this state's create-once replay
    # target for the retry.
    if not _emit_finalized_event(
        {
            "session_id": session_id,
            "finalization_state": state_sha256,
            "complete": receipt.complete,
            "missing_seqs": receipt.missing_seqs,
            "artifact_refs": artifact_refs,
            "supersedes": supersedes,
        },
        trace_id=trace_id,
        vault_binding_id=resolved_binding_id,
        connection=connection,
    ):
        raise MeetingFinalizationError(
            "the finalized event could not be committed; the session is NOT "
            "acknowledged as finalized. Re-trigger — finalization is idempotent."
        )

    if not store.insert(receipt):
        stored = store.get(resolved_binding_id, session_id, state_sha256)
        if stored is not None:
            return {"status": "replayed", "receipt": _receipt_dict(stored)}
        raise MeetingFinalizationError(
            "the finalization receipt could not be persisted; nothing acknowledged."
        )
    return {"status": "finalized", "receipt": _receipt_dict(receipt)}


def maybe_refinalize(
    session_id: str, *, trace_id: str = "", vault_binding_id: str | None = None,
    desktop_device_id: str | None = None,
) -> None:
    """Post-close reconciliation trigger: re-finalize after a late admission.

    Exception-isolated — called from the admission path, which must never fail
    on finalization problems; the close-flow trigger uses
    :func:`finalize_session` directly and reports loudly.
    """
    try:
        session = meeting_ledger.get_meeting_session(session_id)
        if session is None or not session.closed:
            return
        if session.ingress_source == meeting_ledger.SOURCE_DESKTOP:
            session_id = session.session_id
        vault_root = resolve_vault_root()
        if vault_root is None:
            return
        resolved_binding_id = _resolve_binding_id(
            vault_binding_id=vault_binding_id,
            vault_root=vault_root,
        )
        if _backend().latest(resolved_binding_id, session_id) is None:
            # Never finalized (e.g. vault unconfigured at close time) — the
            # close-flow owns first finalization; reconciliation only
            # supersedes an existing one.
            return
        finalize_session(
            session_id,
            trace_id=trace_id,
            vault_binding_id=resolved_binding_id,
            desktop_device_id=desktop_device_id,
        )
    except Exception as exc:
        logger.error(
            "meeting re-finalization failed session=%s: %s", session_id, exc
        )


def _receipt_session_id(session_id: str) -> str:
    # Existing cross-device receipt lookup keeps its historical spelling rules.
    if session_id != session_id.strip() and session_id.strip():
        session = meeting_ledger.get_meeting_session(session_id)
        if session is not None and session.ingress_source == meeting_ledger.SOURCE_DESKTOP:
            return session.session_id
    return session_id


def latest_receipt(
    session_id: str, *, vault_binding_id: str | None = None
) -> Optional[Dict[str, Any]]:
    vault_root = resolve_vault_root()
    resolved_binding_id = _resolve_binding_id(
        vault_binding_id=vault_binding_id,
        vault_root=vault_root,
    )
    receipt = _backend().latest(resolved_binding_id, _receipt_session_id(session_id))
    return _receipt_dict(receipt) if receipt else None


def latest_receipt_for_binding(session_id: str, *, vault_binding_id: str) -> Optional[Dict[str, Any]]:
    """The latest receipt of one already-proven binding (a scoped read, MVR-05B4c6).

    The caller's request context has bound ``vault_binding_id``; the read never
    resolves the process selection or scalar binding runtime, and reads only that
    binding's rows of the binding-scoped receipt table.
    """
    binding = (vault_binding_id or "").strip()
    if not binding:
        raise MeetingFinalizationError("vault_binding_id must be a non-empty string")
    receipt = _backend().latest(binding, _receipt_session_id(session_id))
    return _receipt_dict(receipt) if receipt else None


def _receipt_dict(receipt: FinalizationReceipt) -> Dict[str, Any]:
    return {
        "session_id": receipt.session_id,
        "vault_binding_id": receipt.vault_binding_id,
        "finalization_state": receipt.state_sha256,
        "completeness": "complete" if receipt.complete else "needs_attention",
        "missing_seqs": receipt.missing_seqs,
        "artifact_refs": receipt.artifact_refs,
        "supersedes": receipt.supersedes,
        "finalized_at": _iso(receipt.finalized_at),
    }


__all__ = [
    "latest_receipt_for_binding",
    "FINALIZATION_WRITER",
    "MEETINGS_DIR_DEFAULT",
    "FinalizationReceipt",
    "MeetingFinalizationError",
    "MeetingFinalizationSchemaMissingError",
    "finalize_session",
    "latest_receipt",
    "maybe_refinalize",
    "meetings_dir_rel",
    "resolve_vault_root",
]
