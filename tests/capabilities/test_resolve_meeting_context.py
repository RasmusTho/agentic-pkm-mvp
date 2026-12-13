"""Tests for the read-only `resolve_meeting_context` capability (#6701)."""

from __future__ import annotations

import ast
import inspect
import json
import logging
from pathlib import Path

import pytest

from app.heimdal.entity_register import (
    DEFAULT_REGISTER_DIR,
    KIND_PERSON,
    KIND_PROJECT,
    LIFECYCLE_CANONICAL,
    LIFECYCLE_MERGED,
    LIFECYCLE_PROVISIONAL,
    RegisterEntry,
    entity_note_path,
    render_entity_note,
)
from app.meeting_context import resolve_context as module
from app.meeting_context.resolve_context import (
    MeetingContextRequest,
    resolve_meeting_context,
)


def _seed(vault: Path, *entries: RegisterEntry) -> None:
    for entry in entries:
        path = vault / entity_note_path(entry.entity_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_entity_note(entry), encoding="utf-8")


def _person(entity_id: str, label: str, *aliases: str, lifecycle: str = LIFECYCLE_CANONICAL) -> RegisterEntry:
    return RegisterEntry(entity_id=entity_id, kind=KIND_PERSON, label=label, aliases=aliases, lifecycle=lifecycle)


def _project(entity_id: str, label: str, *aliases: str) -> RegisterEntry:
    return RegisterEntry(entity_id=entity_id, kind=KIND_PROJECT, label=label, aliases=aliases, lifecycle=LIFECYCLE_CANONICAL)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    _seed(
        tmp_path,
        _person("ent:anna-berg", "Anna Berg"),
        _person("ent:anna-lind", "Anna Lind"),
        _person("ent:erik", "Erik Holm", "Erik"),
        _project("ent:orion", "Orion", "Project Orion"),
    )
    return tmp_path


def test_ambiguous_match_is_not_resolved(vault: Path) -> None:
    result = resolve_meeting_context(
        MeetingContextRequest(participants=["Anna", "Anna Berg"], project="Orion"), vault_root=vault
    )
    anna, anna_berg = result.for_role("participant")
    assert anna.state == "ambiguous"
    assert anna.entity_id is None
    assert {c.entity_id for c in anna.candidates} == {"ent:anna-berg", "ent:anna-lind"}
    assert all(0 < c.confidence < 1 for c in anna.candidates)

    assert anna_berg.state == "resolved"
    assert anna_berg.entity_id == "ent:anna-berg"

    (orion,) = result.for_role("project")
    assert orion.state == "resolved"
    assert orion.entity_id == "ent:orion"
    assert orion.candidates[0].source.note_path == entity_note_path("ent:orion")
    assert result.register_status == "ok"


def test_single_partial_match_is_ambiguous_not_resolved(tmp_path: Path) -> None:
    _seed(tmp_path, _person("ent:anna-berg", "Anna Berg"))
    (ref,) = resolve_meeting_context(MeetingContextRequest(participants=["anna"]), vault_root=tmp_path).references
    assert ref.state == "ambiguous"
    assert ref.entity_id is None
    assert [c.match for c in ref.candidates] == ["partial"]


def test_unknown_attendee_unresolved(vault: Path) -> None:
    before = sorted(p.relative_to(vault).as_posix() for p in vault.rglob("*"))
    result = resolve_meeting_context(
        MeetingContextRequest(participants=["Okänd Gäst"], project="Andromeda"), vault_root=vault
    )
    for ref in result.references:
        assert ref.state == "unresolved"
        assert ref.candidates == ()
        assert ref.entity_id is None
        assert ref.confidence == 0.0
    # No provisional entity was minted for the unknown name.
    assert sorted(p.relative_to(vault).as_posix() for p in vault.rglob("*")) == before


def test_kind_mismatch_and_merged_entities_are_not_candidates(tmp_path: Path) -> None:
    _seed(
        tmp_path,
        _project("ent:orion", "Orion"),
        RegisterEntry(
            entity_id="ent:old", kind=KIND_PERSON, label="Erik", lifecycle=LIFECYCLE_MERGED, merged_into="ent:erik"
        ),
    )
    result = resolve_meeting_context(MeetingContextRequest(participants=["Orion", "Erik"]), vault_root=tmp_path)
    assert [ref.state for ref in result.references] == ["unresolved", "unresolved"]


def test_provisional_exact_match_resolves_below_canonical_confidence(tmp_path: Path) -> None:
    _seed(tmp_path, _person("ent:prov:x", "Sara", lifecycle=LIFECYCLE_PROVISIONAL))
    (ref,) = resolve_meeting_context(MeetingContextRequest(participants=["sara"]), vault_root=tmp_path).references
    assert ref.state == "resolved"
    assert ref.confidence < 1.0


def test_malformed_note_is_skipped_without_hiding_healthy_entities(vault: Path) -> None:
    (vault / DEFAULT_REGISTER_DIR / "broken.md").write_text("no frontmatter here", encoding="utf-8")
    result = resolve_meeting_context(MeetingContextRequest(participants=["Erik"]), vault_root=vault)
    assert result.register_status == "partial"
    assert result.skipped_note_count == 1
    (erik,) = result.references
    assert erik.state == "resolved"
    assert erik.entity_id == "ent:erik"


def test_missing_register_reports_missing_and_everything_unresolved(tmp_path: Path) -> None:
    result = resolve_meeting_context(MeetingContextRequest(participants=["Anna"], project="Orion"), vault_root=tmp_path)
    assert result.register_status == "missing"
    assert [ref.state for ref in result.references] == ["unresolved", "unresolved"]
    assert not (tmp_path / DEFAULT_REGISTER_DIR).exists()


_FORBIDDEN_NAMES = {
    "EntityRegister",
    "write_note_relative",
    "write_outbox_event",
    "WriteGuard",
    "mint_provisional",
    "mint_canonical",
}
_FORBIDDEN_IMPORT_PREFIXES = ("app.knowledge.write_ops", "app.services.outbox", "app.db", "sqlalchemy", "httpx")
_FORBIDDEN_CALLS = {"write_text", "write_bytes", "mkdir", "unlink", "rename", "replace", "touch", "execute", "commit"}


def test_no_write_dependency_at_call_site(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Static: the production module imports no write, outbox, DB, or network seam
    # and calls no filesystem-mutating method.
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(_FORBIDDEN_IMPORT_PREFIXES), node.module
            assert not {alias.name for alias in node.names} & _FORBIDDEN_NAMES
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith(_FORBIDDEN_IMPORT_PREFIXES) for a in node.names)
        elif isinstance(node, ast.Name):
            assert node.id not in _FORBIDDEN_NAMES, node.id
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in _FORBIDDEN_CALLS, node.func.attr

    # The call site accepts no write guard, connection, or register object.
    params = set(inspect.signature(resolve_meeting_context).parameters)
    assert params == {"request", "vault_root", "register_dir"}

    # Behavioral: a full resolution, including unknown names, leaves the vault untouched.
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in vault.rglob("*") if p.is_file()}
    monkeypatch.chdir(vault)
    resolve_meeting_context(
        MeetingContextRequest(participants=["Anna", "Nobody"], project="Orion"), vault_root=vault
    )
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in vault.rglob("*") if p.is_file()}
    assert before == after


def test_logs_carry_no_names(vault: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app.meeting_context.resolve_context")
    resolve_meeting_context(
        MeetingContextRequest(participants=["Anna Berg"], project="Orion", description="Budget för Orion"),
        vault_root=vault,
    )
    assert caplog.records
    for record in caplog.records:
        rendered = json.dumps(record.__dict__, default=str)
        for secret in ("Anna", "Orion", "Budget", "ent:"):
            assert secret not in rendered
