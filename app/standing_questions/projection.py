"""Rebuild the derived ``standing_questions`` projection from vault Question notes.

The ``standing_questions`` table is a rebuildable Postgres projection over the
vault-canonical Question notes (DRI discipline). This module owns both the read
(parse notes) and write (TRUNCATE + replay) sides, inlining the one-transaction DB
write via ``app.db.db.conn_rw`` -- the same non-deprecated pattern the episodes and
decisions projection jobs use (``app/jobs/episodes_projection.py``,
``app/jobs/decisions_projection.py``), rather than a separate module under the
deprecated ``app.store`` package (ADR-0013).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import ValidationError

from app.db.db import conn_ro, conn_rw
from app.db.replay_projection_schema import assert_replay_projection_schema
from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
from app.standing_questions.question_store import (
    QUESTION_DIRECTORY,
    legacy_evidence_indices,
    parse_question_note,
    parse_rfc3339_datetime,
)
from app.vault.manager import iter_vault_markdown_files

STANDING_QUESTIONS_TABLE = "standing_questions"
_LOGGER = logging.getLogger(__name__)


class LegacyQuestionEvidenceError(RuntimeError):
    """A complete projection requires explicit historical evidence recovery."""

    def __init__(self, missing: dict[str, tuple[int, ...]]) -> None:
        self.missing = missing
        super().__init__(
            f"Missing content_hash at Question evidence indices {missing}. "
            "Use QuestionStore.recover_legacy_evidence with verified historical observations."
        )


class QuestionsDirectoryMissingError(FileNotFoundError):
    """Raised when the vault's ``questions/`` directory does not exist.

    Distinct from "directory present but legitimately empty" (zero valid notes,
    which is a normal empty projection). A rebuild must never TRUNCATE-and-replay
    against a missing directory -- that would silently wipe an existing projection
    on a transient or misconfigured missing dir. Callers should treat this as a
    hard failure, not an empty result.
    """


@dataclass(frozen=True)
class ProjectionRebuildSummary:
    inserted: int
    skipped_invalid: tuple[dict[str, Any], ...] = ()


def read_standing_questions_projection(vault_binding_id: str) -> list[dict[str, Any]]:
    """Read projected Question rows for one binding.

    The projection module owns SQL access; API routes consume this narrow
    binding-scoped query rather than opening database connections themselves.
    """

    with conn_ro() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT question_id, scope, text, status,
                       (created_at AT TIME ZONE 'UTC')::text AS created_at,
                       registered_via,
                       standing_answer_ref, candidate_answer_ref, evidence,
                       (last_matched_at AT TIME ZONE 'UTC')::text AS last_matched_at,
                       (last_refreshed_at AT TIME ZONE 'UTC')::text AS last_refreshed_at,
                       source_path
                FROM standing_questions
                WHERE vault_binding_id = %s
                ORDER BY created_at, question_id
                """,
                (vault_binding_id,),
            )
            return [dict(row) for row in cur.fetchall()]


def _read_question_notes(
    vault_root: Path | str,
    *,
    require_complete: bool = True,
) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Parse every Question note under the vault's ``questions/`` directory.

    A note that fails frontmatter parsing or schema validation is skipped (collected,
    not raised) so one malformed file cannot abort the rebuild for every valid note.
    Legacy evidence blocks projection replacement before any database operation.
    Raises :class:`QuestionsDirectoryMissingError` if the directory itself is absent.
    """
    resolved_root = Path(vault_root).expanduser().resolve()
    root = resolved_root / QUESTION_DIRECTORY
    if not root.exists():
        raise QuestionsDirectoryMissingError(
            f"questions/ directory not found under vault root: {resolved_root}"
        )
    notes: list[tuple[str, dict[str, Any]]] = []
    skipped: list[dict[str, Any]] = []
    legacy: dict[str, tuple[int, ...]] = {}
    # Reuses the shared vault walker (#2522 nested-vault boundary) instead of a hand-rolled
    # glob, so a nested child vault's notes are never projected into the parent's table.
    for path in sorted(iter_vault_markdown_files(resolved_root, subtree_root=root)):
        if not path.name.startswith("sq-"):
            continue
        source_path = path.relative_to(resolved_root).as_posix()
        try:
            content = path.read_text(encoding="utf-8")
            note = parse_question_note(content)
        except (ValueError, ValidationError) as exc:
            if isinstance(exc, ValidationError) and (missing := legacy_evidence_indices(content)):
                legacy[source_path] = missing
                continue
            skipped.append({"note_path": source_path, "reason": str(exc)})
            continue
        notes.append((source_path, note))
    if legacy:
        error = LegacyQuestionEvidenceError(legacy)
        if require_complete:
            raise error
        # Matching and refresh can still process healthy siblings independently.
        _LOGGER.error("%s", error)
    return notes, skipped


def iter_question_notes(
    vault_root: Path | str, *, require_complete: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    """Report legacy evidence and return healthy notes, or refuse a partial projection read."""
    notes, _skipped = _read_question_notes(vault_root, require_complete=require_complete)
    return notes


#: PostgreSQL stores ``TIMESTAMPTZ`` at microsecond resolution, so the adapter emits at
#: most this many fractional digits. RFC 3339's ``time-secfrac`` is unbounded and the
#: vault keeps every digit; digits below a microsecond carry no queryable information and
#: an over-long literal is rejected outright by the server (``MAXDATELEN`` is 128).
_POSTGRES_FRACTIONAL_DIGITS = 6


def _postgres_timestamptz_value(value: str | None) -> str | None:
    """Adapt a schema-valid RFC 3339 value to a literal PostgreSQL will store.

    The vault remains canonical and retains ``value`` byte-for-byte. This adapter is
    the only place PostgreSQL's timestamp grammar is allowed to matter, so it must
    emit a literal the server accepts for *every* value the write seam admits -- a
    rejected literal aborts the whole TRUNCATE+replay transaction and would leave the
    projection unrebuildable until a human edited the vault note.

    PostgreSQL 16 rejects valid RFC 3339 offsets at and above 16 hours and does not
    accept year ``0000`` directly, so the query-only projection receives a normalized
    UTC literal, with astronomical year zero rendered as PostgreSQL ``0001 BC``.

    Two boundaries are lossy, by construction and on purpose:

    * **Leap seconds fold.** PostgreSQL has no ``:60`` representation; it accepts the
      literal only with a zero fraction and silently folds it to the following minute,
      and rejects it outright with a nonzero fraction. Rather than depend on that
      asymmetry, this adapter folds every ``:60`` itself, so ``2016-12-31T23:59:60Z``
      is stored as ``2017-01-01 00:00:00+00`` -- one second later than the canonical
      vault string, on all 27 announced leap-second dates.
    * **Sub-microsecond digits truncate.** ``time-secfrac`` is unbounded in RFC 3339;
      ``TIMESTAMPTZ`` resolves to microseconds. Digits past
      ``_POSTGRES_FRACTIONAL_DIGITS`` are truncated (never rounded, so no carry can
      ripple back into the seconds field) instead of being handed to the server.

    Both are query-surface approximations of a rebuildable projection, never a change
    to vault truth: the note keeps its exact RFC 3339 string and the projection rebuilds
    from it.

    Leap seconds reach this adapter only on the announced UTC dates admitted by
    ``question_store.ANNOUNCED_LEAP_SECOND_UTC_DATES``: the same
    :func:`parse_rfc3339_datetime` boundary decides write validation and projection,
    so the two seams cannot drift apart. Anything the write seam rejects raises here
    rather than being coerced into a PostgreSQL instant.
    """
    if value is None:
        return None
    timestamp = parse_rfc3339_datetime(value)
    if timestamp is None:
        raise ValueError(f"projection received an invalid RFC 3339 timestamp: {value!r}")
    # A leap second is folded onto the following minute here rather than left for the
    # server: PostgreSQL accepts ":60" only with a zero fraction, so forwarding it would
    # make a fractional announced leap second a hard, permanent rebuild failure.
    is_leap_second = timestamp.second == 60
    second = 0 if is_leap_second else timestamp.second
    year, month, day, hour, minute = timestamp.utc_date_and_minute(
        minute_delta=1 if is_leap_second else 0
    )
    fraction = timestamp.fraction[: _POSTGRES_FRACTIONAL_DIGITS + 1]
    era = ""
    if year <= 0:
        year = 1 - year
        era = " BC"
    return (
        f"{year:04d}-{month:02d}-{day:02d} "
        f"{hour:02d}:{minute:02d}:{second:02d}"
        f"{fraction}+00{era}"
    )


def _replace_projection_rows(
    notes: list[tuple[str, dict[str, Any]]],
    *,
    vault_binding_id: str = COMPATIBILITY_BINDING_ID,
) -> None:
    """Replace every derived row from vault-canonical Question notes in one transaction.

    The binding-scoped DELETE and every replayed INSERT commit together, so a failure mid-replay
    leaves the prior projection intact -- mirroring the episodes projection job's
    single-transaction rebuild.
    """
    with conn_rw() as conn:
        assert_replay_projection_schema(conn, STANDING_QUESTIONS_TABLE)
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {STANDING_QUESTIONS_TABLE} WHERE vault_binding_id = %s",
                (vault_binding_id,),
            )
            for source_path, note in notes:
                cur.execute(
                    f"""
                    INSERT INTO {STANDING_QUESTIONS_TABLE} (
                        vault_binding_id, question_id, scope, text, status, created_at, registered_via,
                        standing_answer_ref, candidate_answer_ref, evidence,
                        last_matched_at, last_refreshed_at, source_path
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                    """,
                    (
                        vault_binding_id,
                        note["question_id"],
                        note["scope"],
                        note["text"],
                        note["status"],
                        _postgres_timestamptz_value(note["created_at"]),
                        note["registered_via"],
                        note.get("standing_answer_ref"),
                        note.get("candidate_answer_ref"),
                        json.dumps(note["evidence"]),
                        _postgres_timestamptz_value(note.get("last_matched_at")),
                        _postgres_timestamptz_value(note.get("last_refreshed_at")),
                        source_path,
                    ),
                )


def rebuild_standing_questions_projection(
    vault_root: Path | str,
    *,
    vault_binding_id: str = COMPATIBILITY_BINDING_ID,
) -> ProjectionRebuildSummary:
    """Replace every derived row with the canonical vault state in one transaction.

    Legacy evidence raises LegacyQuestionEvidenceError before replacement.
    Other malformed notes are skipped and reported. If the
    ``questions/`` directory itself is missing, this raises instead of truncating the
    projection down to nothing -- see :class:`QuestionsDirectoryMissingError`.
    """
    notes, skipped = _read_question_notes(vault_root)
    _replace_projection_rows(notes, vault_binding_id=vault_binding_id)
    return ProjectionRebuildSummary(inserted=len(notes), skipped_invalid=tuple(skipped))


__all__ = [
    "LegacyQuestionEvidenceError",
    "ProjectionRebuildSummary",
    "QuestionsDirectoryMissingError",
    "STANDING_QUESTIONS_TABLE",
    "iter_question_notes",
    "read_standing_questions_projection",
    "rebuild_standing_questions_projection",
]
