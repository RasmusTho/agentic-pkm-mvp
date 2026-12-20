"""Read-only listing of notes from already validated knowledge roots.

This module owns the surface-independent filesystem part of note enumeration.
Callers supply a root that has already passed their context/selection boundary;
this module never resolves an ambient vault, imports an HTTP surface, or writes
to the root.  Presentation and metadata enrichment remain with each caller.
"""

from __future__ import annotations

import heapq
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.text.helpers import extract_title, split_frontmatter
from app.vault.manager import is_vault_root, nearest_enclosing_vault_root


@dataclass(frozen=True)
class KnowledgeNote:
    """One readable Markdown note yielded by the listing boundary."""

    note_path: str
    body: str


@dataclass(frozen=True)
class KnowledgeNotePage:
    """A stable, cursor-paginated page plus truthful source health counts."""

    notes: tuple[KnowledgeNote, ...]
    total_notes: int
    filtered_notes: int
    has_next: bool
    previous_cursor: str | None
    unreadable_notes: int


def iter_note_files(
    vault_root: Path,
    *,
    on_file_error: Callable[[str], None] | None = None,
) -> Iterator[tuple[Path, str]]:
    """Yield parent-owned Markdown files beneath ``vault_root``.

    Hidden directories and deeper initialized vault roots are pruned before
    descent.  A symlink is yielded only when its resolved target remains owned
    by the selected root, so a link cannot bypass either boundary.  File-level
    ownership failures are reported through ``on_file_error`` when supplied;
    healthy siblings remain enumerable.
    """

    root = Path(vault_root)
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        kept: list[str] = []
        for name in dirnames:
            if name.startswith("."):
                continue
            child = Path(dirpath) / name
            if is_vault_root(child):
                continue
            kept.append(name)
        dirnames[:] = sorted(kept)

        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            candidate = Path(dirpath) / filename
            if on_file_error is None:
                candidate_is_symlink = candidate.is_symlink()
            else:
                try:
                    candidate_is_symlink = stat.S_ISLNK(candidate.lstat().st_mode)
                except (OSError, UnicodeError):
                    safe_path = _vault_relative(candidate, root)
                    if safe_path is not None:
                        on_file_error(safe_path)
                    continue
            if candidate_is_symlink:
                try:
                    real = candidate.resolve()
                except OSError:
                    continue
                if nearest_enclosing_vault_root(real, search_root=root) != root.resolve():
                    continue
            safe_path = _vault_relative(candidate, root)
            if safe_path is not None:
                yield candidate, safe_path


def list_notes(
    vault_root: Path,
    *,
    query: str = "",
    limit: int,
    cursor: str | None = None,
    include: Callable[[KnowledgeNote], bool] | None = None,
) -> KnowledgeNotePage:
    """List readable notes from one validated root in stable path order.

    ``query`` is a literal, case-insensitive match over the vault-relative path,
    frontmatter title, and parsed Markdown body.  ``include`` is an optional
    client-owned enrichment/filter predicate evaluated only after a note is
    readable and matches ``query``.  The predicate is intentionally supplied by
    the caller so metadata and presentation policy do not leak into this owner.
    """

    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if not isinstance(query, str):
        raise TypeError("query must be a string")

    needle = query.strip().casefold()
    cursor_path = str(cursor or "").strip() or None
    total_notes = 0
    filtered_notes = 0
    unreadable_notes = 0
    page_window_limit = limit + 1
    selected_heap: list[tuple[str, KnowledgeNote]] = []
    previous_cursor_heap: list[str] = []

    def record_file_error(safe_path: str) -> None:
        nonlocal total_notes, unreadable_notes
        if not _is_hidden_path(safe_path):
            total_notes += 1
            unreadable_notes += 1

    for candidate, safe_path in iter_note_files(vault_root, on_file_error=record_file_error):
        if _is_hidden_path(safe_path):
            continue
        try:
            if not stat.S_ISREG(candidate.stat().st_mode):
                continue
            body = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            record_file_error(safe_path)
            continue

        total_notes += 1
        note = KnowledgeNote(note_path=safe_path, body=body)
        if needle and not _matches_literal(note, needle):
            continue
        if include is not None and not include(note):
            continue
        filtered_notes += 1

        if cursor_path is not None and note.note_path <= cursor_path:
            heapq.heappush(previous_cursor_heap, note.note_path)
            if len(previous_cursor_heap) > limit + 1:
                heapq.heappop(previous_cursor_heap)
            continue

        key = _invert_lex(note.note_path)
        if len(selected_heap) < page_window_limit:
            heapq.heappush(selected_heap, (key, note))
        elif key > selected_heap[0][0]:
            heapq.heapreplace(selected_heap, (key, note))

    selected = sorted((item[1] for item in selected_heap), key=lambda note: note.note_path)
    previous_window = sorted(previous_cursor_heap)
    previous_cursor = previous_window[0] if len(previous_window) > limit else None
    return KnowledgeNotePage(
        notes=tuple(selected[:limit]),
        total_notes=total_notes,
        filtered_notes=filtered_notes,
        has_next=len(selected) > limit,
        previous_cursor=previous_cursor,
        unreadable_notes=unreadable_notes,
    )


def _matches_literal(note: KnowledgeNote, needle: str) -> bool:
    if needle in note.note_path.casefold():
        return True
    title = _note_title(note.body, fallback=Path(note.note_path).stem)
    if needle in title.casefold():
        return True
    _, parsed_body = split_frontmatter(note.body)
    return needle in parsed_body.casefold()


def _note_title(body: str, *, fallback: str) -> str:
    if body.startswith("---\n"):
        lines = body.splitlines()
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() == "title":
                parsed = value.strip().strip('"').strip("'")
                if parsed:
                    return parsed
    return extract_title(body, fallback=fallback)


def _is_hidden_path(safe_path: str) -> bool:
    parts = PurePosixPath(safe_path).parts
    return any(part.startswith(".") for part in parts[:-1])


def _vault_relative(path: Path, vault_root: Path) -> str | None:
    try:
        return path.relative_to(vault_root).as_posix()
    except ValueError:
        return None


def _invert_lex(value: str) -> str:
    return "".join(chr(0x10FFFF - ord(char)) for char in value)


__all__ = ["KnowledgeNote", "KnowledgeNotePage", "iter_note_files", "list_notes"]
