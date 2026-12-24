"""Guarded, vault-canonical storage for human-terminal Question notes."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker

from app.knowledge.contracts import WriteReceipt
from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.write_ops import read_note_text_with_version, write_note_relative
from app.vault.manager import nearest_enclosing_vault_root
from app.write_guard import DEFAULT_WRITE_GUARD, WriteGuard
from scripts.yaml_roundtrip import dump_frontmatter, load_frontmatter

WRITE_ACTION = "standing_questions.write_note"
QUESTION_DIRECTORY = "questions"
_HUMAN_OWNED_FIELDS = frozenset({"text", "status"})
_REVIEW_FIELDS = frozenset({"status", "candidate_answer_ref", "standing_answer_ref"})
_SYSTEM_OWNED_FIELDS = frozenset(
    {
        "evidence",
        "candidate_answer_ref",
        "standing_answer_ref",
        "last_matched_at",
        "last_refreshed_at",
    }
)
_IMMUTABLE_FIELDS = frozenset({"question_id", "scope", "created_at", "registered_via"})
_QUESTION_ID_RE = re.compile(r"^sq-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_RFC3339_DATETIME_RE = re.compile(
    r"^(?P<year>[0-9]{4})-(?P<month>0[1-9]|1[0-2])-(?P<day>[0-9]{2})"
    r"[Tt](?P<hour>[01][0-9]|2[0-3]):(?P<minute>[0-5][0-9]):"
    r"(?P<second>[0-5][0-9]|60)(?P<fraction>\.[0-9]+)?"
    r"(?P<timezone>[Zz]|(?P<offset_sign>[+-])"
    r"(?P<offset_hour>[01][0-9]|2[0-3]):(?P<offset_minute>[0-5][0-9]))$",
    re.ASCII,
)
#: UTC dates (year, month, day) on which a leap second was actually announced and
#: inserted at ``23:59:60Z``, per the IERS Bulletin C leap-second announcements.
#:
#: MAINTENANCE: this table is repo-local and hand-maintained on purpose — validation
#: must never perform a network lookup, and a durable-write seam must not depend on an
#: external service being reachable. When IERS announces a new leap second, add its UTC
#: date here and bump ``ANNOUNCED_LEAP_SECOND_TABLE_REVIEWED``. Until then, a ``:60``
#: second at any other instant is rejected, not stored. See
#: ``docs/STANDING_QUESTIONS/STORE_QUESTION_NOTES_AND_PROJECTION.md :: What This Task Does``.
ANNOUNCED_LEAP_SECOND_UTC_DATES: frozenset[tuple[int, int, int]] = frozenset(
    {
        (1972, 6, 30),
        (1972, 12, 31),
        (1973, 12, 31),
        (1974, 12, 31),
        (1975, 12, 31),
        (1976, 12, 31),
        (1977, 12, 31),
        (1978, 12, 31),
        (1979, 12, 31),
        (1981, 6, 30),
        (1982, 6, 30),
        (1983, 6, 30),
        (1985, 6, 30),
        (1987, 12, 31),
        (1989, 12, 31),
        (1990, 12, 31),
        (1992, 6, 30),
        (1993, 6, 30),
        (1994, 6, 30),
        (1995, 12, 31),
        (1997, 6, 30),
        (1998, 12, 31),
        (2005, 12, 31),
        (2008, 12, 31),
        (2012, 6, 30),
        (2015, 6, 30),
        (2016, 12, 31),
    }
)
#: Date this repo-local table was last reconciled against the IERS announcements.
#: No leap second has been announced since 2016-12-31.
ANNOUNCED_LEAP_SECOND_TABLE_REVIEWED = "2026-07-28"
_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schemas" / "question-note.schema.json"
_LOGGER = logging.getLogger(__name__)
_QUESTION_NOTE_FORMAT_CHECKER = FormatChecker()


@dataclass(frozen=True)
class Rfc3339DateTime:
    """Parsed components shared by validation and projection adaptation."""

    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int
    fraction: str
    offset_minutes: int

    def utc_date_and_minute(
        self, *, minute_delta: int = 0
    ) -> tuple[int, int, int, int, int]:
        """Return the offset-adjusted UTC calendar date, hour, and minute.

        ``minute_delta`` shifts the result by whole minutes. The projection boundary
        passes ``1`` to fold a leap second onto the following minute; no caller needs a
        larger shift, and a larger one is refused by :func:`_shift_gregorian_date`
        because the legal offset range (±23:59) plus one minute can never move the
        calendar date by more than a day.
        """
        utc_minute, minute = divmod(
            self.hour * 60 + self.minute - self.offset_minutes + minute_delta,
            60,
        )
        day_delta, hour = divmod(utc_minute, 24)
        year, month, day = _shift_gregorian_date(
            self.year,
            self.month,
            self.day,
            day_delta,
        )
        return year, month, day, hour, minute


def _is_gregorian_leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_in_gregorian_month(year: int, month: int) -> int:
    if month == 2:
        return 29 if _is_gregorian_leap_year(year) else 28
    return 30 if month in {4, 6, 9, 11} else 31


def _shift_gregorian_date(
    year: int, month: int, day: int, day_delta: int
) -> tuple[int, int, int]:
    """Shift a proleptic Gregorian date by at most one day."""
    if day_delta not in {-1, 0, 1}:
        raise ValueError("RFC 3339 offset adjustment cannot exceed one day")
    if day_delta == 0:
        return year, month, day
    if day_delta == -1:
        if day > 1:
            return year, month, day - 1
        if month > 1:
            previous_month = month - 1
            return year, previous_month, _days_in_gregorian_month(year, previous_month)
        return year - 1, 12, 31
    if day < _days_in_gregorian_month(year, month):
        return year, month, day + 1
    if month < 12:
        return year, month + 1, 1
    return year + 1, 1, 1


def _is_announced_leap_second(timestamp: Rfc3339DateTime) -> bool:
    """Check whether a local ``:60`` maps to an announced UTC leap second.

    RFC 3339 permits ``:60`` only where a leap second was actually announced, so a
    legal *position* (a June/December month-end ``23:59`` UTC) is not sufficient.
    Acceptance is decided against :data:`ANNOUNCED_LEAP_SECOND_UTC_DATES`.
    """
    utc_year, utc_month, utc_day, utc_hour, utc_minute = timestamp.utc_date_and_minute()
    return (
        (utc_hour, utc_minute) == (23, 59)
        and (utc_year, utc_month, utc_day) in ANNOUNCED_LEAP_SECOND_UTC_DATES
    )


def parse_rfc3339_datetime(value: str) -> Rfc3339DateTime | None:
    """Return validated RFC 3339 components, or ``None`` for an invalid value."""
    match = _RFC3339_DATETIME_RE.fullmatch(value)
    if match is None:
        return None
    year = int(match.group("year"))
    month = int(match.group("month"))
    day = int(match.group("day"))
    # RFC 3339 uses a four-digit proleptic Gregorian year and includes 0000.
    # datetime.strptime() rejects that boundary, so validate the calendar directly.
    if not 1 <= day <= _days_in_gregorian_month(year, month):
        return None
    offset_minutes = 0
    if match.group("timezone") not in {"Z", "z"}:
        offset_minutes = int(match.group("offset_hour")) * 60 + int(
            match.group("offset_minute")
        )
        if match.group("offset_sign") == "-":
            offset_minutes = -offset_minutes
    timestamp = Rfc3339DateTime(
        year=year,
        month=month,
        day=day,
        hour=int(match.group("hour")),
        minute=int(match.group("minute")),
        second=int(match.group("second")),
        fraction=match.group("fraction") or "",
        offset_minutes=offset_minutes,
    )
    # RFC 3339 admits ":60" only where a leap second was announced, so a legal
    # position is not enough; the value is checked against the announced table.
    if timestamp.second == 60 and not _is_announced_leap_second(timestamp):
        return None
    return timestamp


@_QUESTION_NOTE_FORMAT_CHECKER.checks("date-time")
def _is_rfc3339_datetime(value: object) -> bool:
    """Validate the schema's RFC 3339 boundary without optional package imports."""
    if not isinstance(value, str):
        # JSON Schema's format assertion only applies after the type keyword.
        return True
    return parse_rfc3339_datetime(value) is not None


class HumanOwnedFieldMutationError(ValueError):
    """Raised before a write when an engine attempts to change human-owned content."""


class InvalidQuestionReviewTransition(ValueError):
    """Raised when a review action asks for a transition outside SQ-05's contract."""


def mint_question_id() -> str:
    return f"sq-{uuid.uuid4()}"


def question_note_path(question_id: str) -> str:
    _validate_question_id(question_id)
    return f"{QUESTION_DIRECTORY}/{question_id}.md"


def _validate_question_id(question_id: str) -> None:
    if not _QUESTION_ID_RE.fullmatch(question_id):
        raise ValueError("question_id must use the sq-<uuid> namespace")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _schema_validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    # This seam owns its checker instead of relying on jsonschema's optional dependency
    # discovery. A stale host environment must not turn "format: date-time" into a no-op.
    return Draft202012Validator(schema, format_checker=_QUESTION_NOTE_FORMAT_CHECKER)


def validate_question_note(note: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a Question-note frontmatter payload and return a detached dict."""
    payload = dict(note)
    _schema_validator().validate(payload)
    return payload


def serialize_question_note(note: Mapping[str, Any]) -> str:
    payload = validate_question_note(note)
    # Shared round-trip helper (app.episodes.notes and 30+ other modules), not a
    # hand-rolled YAML split/dump -- keeps frontmatter parsing/rendering in one place.
    return dump_frontmatter(payload, payload["text"])


def parse_question_note(content: str) -> dict[str, Any]:
    metadata, _body = load_frontmatter(content)
    return validate_question_note(metadata)


def legacy_evidence_indices(content: str) -> tuple[int, ...]:
    """Recognize only notes whose sole schema errors are missing evidence hashes."""
    metadata, _ = load_frontmatter(content)
    missing: list[int] = []
    for error in _schema_validator().iter_errors(metadata):
        if (
            error.validator != "required"
            or len(error.path) != 2
            or error.path[0] != "evidence"
            or set(error.validator_value).difference(error.instance) != {"content_hash"}
        ):
            return ()
        missing.append(error.path[1])
    return tuple(missing)


@dataclass(frozen=True)
class HistoricalEvidence:
    """A trusted archive's match identity and digest, plus the original source bytes."""

    scope: str
    artifact_ref: str
    source_stream: str
    provenance_ref: str
    matched_at: str
    content_hash: str
    raw_bytes: bytes = field(repr=False)

    def matches(self, scope: str, entry: Mapping[str, str]) -> bool:
        if (
            self.scope != scope
            or not self.artifact_ref.strip()
            or not self.source_stream.strip()
            or not self.provenance_ref.strip()
            or self.provenance_ref != entry["provenance_ref"]
            or self.artifact_ref != entry["artifact_ref"]
            or self.source_stream != entry["source_stream"]
            or self.matched_at != entry["matched_at"]
            or hashlib.sha256(self.raw_bytes).hexdigest() != self.content_hash
        ):
            return False
        # The old matcher accepted inline text or Path.read_text() with universal
        # newlines. Only quote comparison can use the latter view, never the digest.
        text = self.raw_bytes.decode("utf-8")
        span = entry["quoted_span"]
        return bool(span.strip()) and (
            span in text or span in text.replace("\r\n", "\n").replace("\r", "\n")
        )


class QuestionStore:
    """The sole production seam for writes to Question notes.

    The store deliberately exposes two write classes. New notes are created only
    by a caller that represents an already-confirmed registration. Existing notes
    can receive only bounded system-owned updates from the engine.
    """

    def __init__(self, vault_root: Path | str, *, write_guard: WriteGuard | None = None) -> None:
        self.vault_root = Path(vault_root).expanduser().resolve()
        self.write_guard = write_guard or DEFAULT_WRITE_GUARD

    def create_question(
        self,
        *,
        text: str,
        scope: str,
        registered_via: str,
        question_id: str | None = None,
        created_at: str | None = None,
    ) -> tuple[dict[str, Any], WriteReceipt]:
        question_id = question_id or mint_question_id()
        _validate_question_id(question_id)
        note: dict[str, Any] = {
            "question_id": question_id,
            "scope": scope,
            "text": text,
            "status": "open",
            "created_at": created_at if created_at is not None else _utc_now(),
            "registered_via": registered_via,
            "standing_answer_ref": None,
            "candidate_answer_ref": None,
            "evidence": [],
            "last_matched_at": None,
            "last_refreshed_at": None,
        }
        path = self._path(question_id)
        if path.exists():
            raise FileExistsError(f"Question note already exists: {question_id}")
        receipt = self._write(note)
        return note, receipt

    def read_question(self, question_id: str) -> dict[str, Any]:
        note, _version = self.read_question_with_version(question_id)
        return note

    def read_question_with_version(self, question_id: str) -> tuple[dict[str, Any], str]:
        """Read a Question note and return its exact-byte version token."""

        content, version = read_note_text_with_version(self._path(question_id))
        return parse_question_note(content), version

    def recover_legacy_evidence(
        self,
        question_id: str,
        *,
        expected_version: str,
        observations: Mapping[int, HistoricalEvidence],
    ) -> WriteReceipt:
        """Fill only absent hashes for one explicitly reviewed note, all or nothing."""
        path = self._path(question_id)
        if (
            path.resolve() != path
            or nearest_enclosing_vault_root(path, search_root=self.vault_root) != self.vault_root
        ):
            raise ValueError("Recovery requires a canonical Question path in the selected vault")
        content, version = read_note_text_with_version(path)
        if version != expected_version:
            raise KnowledgeWriteConflict("Question changed before legacy evidence recovery")
        missing = legacy_evidence_indices(content)
        if not missing or set(missing) != set(observations):
            raise ValueError("Supply exactly the missing legacy evidence observations")
        note, _ = load_frontmatter(content)
        if note["question_id"] != question_id:
            raise ValueError("Question identity does not match the recovery path")
        for index in missing:
            entry = note["evidence"][index]
            source = observations[index]
            if not source.matches(note["scope"], entry):
                raise ValueError(f"Unverified historical observation for evidence[{index}]")
            note["evidence"][index] = {**entry, "content_hash": source.content_hash}

        return self._write(note, expected_version=version, recovery_from=content)

    def update_system_fields(
        self, question_id: str, updates: Mapping[str, Any]
    ) -> tuple[dict[str, Any], WriteReceipt]:
        current, expected_version = self.read_question_with_version(question_id)
        return self._update_system_fields_from_current(
            question_id, current, updates, expected_version=expected_version
        )

    def update_system_fields_if_unchanged(
        self,
        question_id: str,
        expected: Mapping[str, Any],
        updates: Mapping[str, Any],
        *,
        expected_version: str,
    ) -> tuple[dict[str, Any], WriteReceipt]:
        """Apply a bounded system update only if the note bytes are unchanged.

        Refresh and review paths can observe the same Question concurrently. The
        version token is computed from the exact bytes read and enforced by the
        knowledge adapter, so a stale refresh cannot replace a newer candidate,
        acceptance, dismissal, or human status change.
        """

        content, current_version = read_note_text_with_version(self._path(question_id))
        if current_version != expected_version:
            raise KnowledgeWriteConflict(
                f"Question note bytes changed before conditional update: {question_id}"
            )
        current = parse_question_note(content)
        if dict(current) != dict(expected):
            raise KnowledgeWriteConflict(
                f"Question note changed before conditional update: {question_id}"
            )
        return self._update_system_fields_from_current(
            question_id, current, updates, expected_version=expected_version
        )

    def update_review_fields_if_unchanged(
        self,
        question_id: str,
        expected: Mapping[str, Any],
        updates: Mapping[str, Any],
        *,
        expected_version: str,
    ) -> tuple[dict[str, Any], WriteReceipt]:
        """Apply one explicit human review transition against exact Question bytes.

        The ordinary engine seam deliberately cannot write ``status``. This
        separately named seam admits only the bounded SQ-05 transitions and
        still uses the exact-byte conditional write port, so an evidence refresh
        or another review cannot be overwritten by a stale page observation.
        """

        content, current_version = read_note_text_with_version(self._path(question_id))
        if current_version != expected_version:
            raise KnowledgeWriteConflict(
                f"Question note bytes changed before conditional review update: {question_id}"
            )
        current = parse_question_note(content)
        if dict(current) != dict(expected):
            raise KnowledgeWriteConflict(
                f"Question note changed before conditional review update: {question_id}"
            )

        changes = dict(updates)
        unknown = set(changes) - _REVIEW_FIELDS
        if unknown:
            raise HumanOwnedFieldMutationError(
                "review transition cannot mutate Question fields: "
                + ", ".join(sorted(unknown))
            )
        if not changes:
            raise InvalidQuestionReviewTransition("review transition must change a field")

        next_status = changes.get("status", current["status"])
        next_candidate = changes.get("candidate_answer_ref", current.get("candidate_answer_ref"))
        next_answer = changes.get("standing_answer_ref", current.get("standing_answer_ref"))
        valid = False
        if current["status"] == "open" and next_status == "answered":
            valid = bool(
                isinstance(next_answer, str)
                and next_answer.strip()
                and current.get("candidate_answer_ref")
                and next_candidate is None
            )
        elif current["status"] == "open" and next_status == "closed":
            valid = set(changes) == {"status"}
        elif current["status"] == "closed" and next_status == "open":
            # Reopening changes only the human-owned status. A prior standing
            # answer remains attached to the Question and is not cleared by
            # close/reopen.
            valid = set(changes) == {"status"}
        elif "status" not in changes:
            valid = (
                current["status"] == "open"
                and isinstance(current.get("candidate_answer_ref"), str)
                and next_candidate is None
                and "candidate_answer_ref" in changes
                and "standing_answer_ref" not in changes
            )

        if not valid:
            raise InvalidQuestionReviewTransition(
                f"invalid review transition from {current['status']!r}"
            )

        updated = {**current, **changes}
        receipt = self._write(updated, expected_version=expected_version)
        return updated, receipt

    def _update_system_fields_from_current(
        self,
        question_id: str,
        current: Mapping[str, Any],
        updates: Mapping[str, Any],
        *,
        expected_version: str | None = None,
    ) -> tuple[dict[str, Any], WriteReceipt]:
        changes = dict(updates)
        forbidden = set(changes) & (_HUMAN_OWNED_FIELDS | _IMMUTABLE_FIELDS)
        unknown = set(changes) - _SYSTEM_OWNED_FIELDS
        if forbidden or unknown:
            fields = ", ".join(sorted(forbidden | unknown))
            _LOGGER.warning(
                "Rejected Standing Questions engine write for human-owned or unsupported fields: %s",
                fields,
            )
            raise HumanOwnedFieldMutationError(
                f"engine cannot mutate Question-note fields: {fields}"
            )
        if "evidence" in changes:
            evidence = changes["evidence"]
            if not isinstance(evidence, list) or evidence[: len(current["evidence"])] != current["evidence"]:
                raise ValueError("engine evidence updates must append to the existing evidence list")
        updated = {**current, **changes}
        receipt = self._write(updated, expected_version=expected_version)
        return updated, receipt

    def _path(self, question_id: str) -> Path:
        return self.vault_root / question_note_path(question_id)

    def _write(
        self,
        note: Mapping[str, Any],
        *,
        expected_version: str | None = None,
        recovery_from: str | None = None,
    ) -> WriteReceipt:
        payload = validate_question_note(note)
        # This is the production seam assertion. It runs before serialisation,
        # path creation, or any filesystem mutation; write_note_relative repeats
        # the guard at the shared port as defense in depth.
        self.write_guard.assert_writes_allowed(WRITE_ACTION)
        if recovery_from is None:
            content = serialize_question_note(payload)
        else:
            # Preserve the exact suffix after load_frontmatter's closing delimiter,
            # including any human-edited Markdown, blank lines and line endings.
            suffix = recovery_from.split("---", 2)[2]
            content = dump_frontmatter(payload, "").removesuffix("\n") + suffix
            if parse_question_note(content) != payload:
                raise ValueError("Recovered Question note did not round-trip")
        receipt = write_note_relative(
            question_note_path(payload["question_id"]),
            content,
            vault_root=self.vault_root,
            action=WRITE_ACTION,
            write_guard=self.write_guard,
            expected_version=expected_version,
            writer_identity="standing_questions.legacy_evidence_recovery" if recovery_from is not None else None,
        )
        return replace(receipt, operation=WRITE_ACTION)


__all__ = [
    "ANNOUNCED_LEAP_SECOND_TABLE_REVIEWED",
    "ANNOUNCED_LEAP_SECOND_UTC_DATES",
    "HistoricalEvidence",
    "HumanOwnedFieldMutationError",
    "InvalidQuestionReviewTransition",
    "QUESTION_DIRECTORY",
    "QuestionStore",
    "Rfc3339DateTime",
    "WRITE_ACTION",
    "legacy_evidence_indices",
    "mint_question_id",
    "parse_question_note",
    "parse_rfc3339_datetime",
    "question_note_path",
    "serialize_question_note",
    "validate_question_note",
]
