"""Reactivation owns admission and receipts while projection owners replace their rows."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest


class _Cursor:
    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self.cursor = cursor

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_args: object) -> None:
        self.cursor.close()

    def execute(self, query: str, parameters: tuple[Any, ...]) -> None:
        self.cursor.execute(
            query.replace("public.", "").replace("%s", "?").replace("::jsonb", ""), parameters
        )

    def fetchone(self) -> Any:
        return self.cursor.fetchone()


class _Connection:
    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.create_function(
            "to_regclass",
            1,
            lambda name: name if name in {"public.episodes", "public.standing_questions"} else None,
        )
        self.db.executescript(
            """
            CREATE TABLE episodes (
                vault_binding_id, episode_id, scope, title, time_start, time_end, closed,
                segmentation, parent_episode, space, protagonists, goal, causation,
                derived_from, note_path, PRIMARY KEY (vault_binding_id, episode_id)
            );
            CREATE TABLE standing_questions (
                vault_binding_id, question_id, scope, text, status, created_at, registered_via,
                standing_answer_ref, candidate_answer_ref, evidence, last_matched_at,
                last_refreshed_at, source_path, PRIMARY KEY (vault_binding_id, question_id)
            );
            """
        )

    def cursor(self) -> _Cursor:
        return _Cursor(self.db.cursor())

    @contextmanager
    def transaction(self):
        with self.db:
            yield self


def _install_database(monkeypatch: pytest.MonkeyPatch) -> _Connection:
    from app.db import db
    from app.instance import binding_removal
    from app.jobs import episodes_projection
    from app.standing_questions import projection

    connection = _Connection()
    monkeypatch.setattr(db, "conn_rw", connection.transaction)
    monkeypatch.setattr(episodes_projection, "conn_rw", connection.transaction)
    monkeypatch.setattr(projection, "conn_rw", connection.transaction)
    monkeypatch.setattr(episodes_projection, "assert_replay_projection_schema", lambda *_args: None)
    monkeypatch.setattr(projection, "assert_replay_projection_schema", lambda *_args: None)
    monkeypatch.setattr(binding_removal, "_database_configured", lambda: True)
    return connection


def _source(root: Path) -> tuple[str, str]:
    from app.episodes.notes import render_episode_note
    from app.standing_questions.question_store import QuestionStore
    from app.write_guard import WriteGuard

    episode_id = "ep-11111111-2222-4333-8444-555555555555"
    fields = {
        "episode_id": episode_id,
        "scope": "work",
        "title": "Synthetic episode",
        "time": {"start": "2026-07-11T10:00:00Z", "closed": False},
        "space": [],
        "protagonists": [],
        "goal": [],
        "causation": [],
        "parent_episode": None,
        "segmentation": "proposed",
        "derived_from": [],
    }
    (root / "episodes").mkdir(exist_ok=True)
    (root / "episodes" / f"{episode_id}.md").write_text(
        render_episode_note(fields), encoding="utf-8"
    )
    question, _ = QuestionStore(
        root, write_guard=WriteGuard(snapshot_fn=lambda: {"state": "healthy"})
    ).create_question(text="Synthetic question", scope="work", registered_via="explicit")
    return episode_id, question["question_id"]


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.services import outbox
    from tests._mvr06b_handoff_harness import mvr06b_instance, stub_settings_reload

    for name in ("DATABASE_URL", "DB_DSN"):
        monkeypatch.delenv(name, raising=False)
    runtime, _first, (second,) = mvr06b_instance(tmp_path, monkeypatch)
    stub_settings_reload(monkeypatch)
    events: dict[str, tuple[str, str]] = {}
    monkeypatch.setattr(outbox, "_self_owned_database_is_named", lambda: False)

    def write(event, *, idempotency_key, vault_binding_id, **_kwargs):
        identity = (vault_binding_id, event.payload["relative_path"])
        assert events.setdefault(idempotency_key, identity) == identity
        return idempotency_key

    monkeypatch.setattr(outbox, "write_outbox_event", write)
    runtime.binding_lifecycle_operations = replace(
        runtime.require_binding_lifecycle_operations(),
        drain_outbox=lambda **_kwargs: {"terminal_row_ids": list(events)},
    )
    return runtime, second.vault_binding_id, Path(second.path), events


def _rebuild(runtime, binding_id: str, root: Path):
    from app.instance.binding_removal import _production_rebuild

    return _production_rebuild(
        runtime,
        binding_id=binding_id,
        root=root,
        content_epoch=2,
        reactivation_id="synthetic-reactivation",
    )


def test_reactivation_projections_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp

    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from app.episodes.notes import parse_validated_episode_note
    from app.jobs.episodes_projection import rebuild_episodes_projection
    from app.standing_questions.projection import (
        QuestionsDirectoryMissingError,
        rebuild_standing_questions_projection,
    )
    from app.standing_questions.question_store import parse_question_note
    from scripts.package_registry import load_registry, violated_rule

    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    imports = ("app.jobs.episodes_projection", "app.standing_questions.projection")
    assert all(
        not graph.get_import_details(importer="app.instance.binding_removal", imported=name)
        for name in imports
    )

    fixture = tmp_path / "import-probe"
    for package in (
        "app",
        "app/instance",
        "app/instance/nested",
        "app/jobs",
        "app/standing_questions",
    ):
        path = fixture / package
        path.mkdir(parents=True, exist_ok=True)
        (path / "__init__.py").write_text("", encoding="utf-8")
    for module in ("app/jobs/episodes_projection.py", "app/standing_questions/projection.py"):
        (fixture / module).write_text("", encoding="utf-8")
    for module, source in (
        ("app/instance/qualified.py", "import app.jobs.episodes_projection"),
        ("app/instance/fromlist.py", "from app.standing_questions import projection"),
        ("app/instance/nested/relative.py", "from ...jobs import episodes_projection"),
    ):
        (fixture / module).write_text(source + "\n", encoding="utf-8")
    probe = """
import grimp, json
graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
print(json.dumps(sorted((source, target)
    for source in ("app.instance.qualified", "app.instance.fromlist", "app.instance.nested.relative")
    for target in graph.find_modules_directly_imported_by(source)
    if target in ("app.jobs.episodes_projection", "app.standing_questions.projection"))))
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=fixture,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    edges = {tuple(edge) for edge in json.loads(result.stdout)}
    assert edges == {
        ("app.instance.qualified", "app.jobs.episodes_projection"),
        ("app.instance.fromlist", "app.standing_questions.projection"),
        ("app.instance.nested.relative", "app.jobs.episodes_projection"),
    }
    registry = load_registry()
    assert all(
        violated_rule(registry, source, target) == "memory-forward-only" for source, target in edges
    )

    runtime, binding_id, root, events = _runtime(tmp_path / "runtime", monkeypatch)
    episode_id, question_id = _source(root)
    connection = _install_database(monkeypatch)
    real = runtime.require_binding_lifecycle_operations()
    production = production_binding_lifecycle_operations()
    assert production.rebuild_episodes_projection is rebuild_episodes_projection
    assert production.rebuild_standing_questions_projection is rebuild_standing_questions_projection
    assert production.questions_directory_missing_error is QuestionsDirectoryMissingError
    for operation in (real.rebuild_episodes_projection, real.rebuild_standing_questions_projection):
        operation(root, vault_binding_id="other-binding")
    receipt = _rebuild(runtime, binding_id, root)
    assert receipt["projections"] == ["episodes", "standing_questions"]
    assert receipt["files"] >= 2 and len(receipt["manifest_sha256"]) == 64
    assert receipt["queue"] == "none" and receipt["settled_rows"] == len(events)
    assert connection.db.execute(
        "SELECT vault_binding_id, episode_id FROM episodes ORDER BY 1"
    ).fetchall() == sorted([(binding_id, episode_id), ("other-binding", episode_id)])
    assert connection.db.execute(
        "SELECT vault_binding_id, question_id FROM standing_questions ORDER BY 1"
    ).fetchall() == sorted([(binding_id, question_id), ("other-binding", question_id)])

    # Independent providers implement the same replacement contract for the same consumer.
    rows: dict[str, dict[str, str]] = {"episodes": {}, "questions": {}}

    class MissingQuestions(FileNotFoundError):
        pass

    def episodes(path: Path, *, vault_binding_id: str) -> None:
        rows["episodes"][vault_binding_id] = parse_validated_episode_note(
            (path / "episodes" / f"{episode_id}.md").read_text(encoding="utf-8")
        )["episode_id"]

    def questions(path: Path, *, vault_binding_id: str) -> None:
        directory = path / "questions"
        if not directory.exists():
            raise MissingQuestions()
        rows["questions"][vault_binding_id] = parse_question_note(
            next(directory.glob("sq-*.md")).read_text(encoding="utf-8")
        )["question_id"]

    runtime.binding_lifecycle_operations = replace(
        real,
        rebuild_episodes_projection=episodes,
        rebuild_standing_questions_projection=questions,
        questions_directory_missing_error=MissingQuestions,
    )
    assert _rebuild(runtime, binding_id, root) == receipt
    assert rows == {"episodes": {binding_id: episode_id}, "questions": {binding_id: question_id}}
    (root / "questions").rename(root / "questions-hidden")
    assert _rebuild(runtime, binding_id, root)["projections"] == ["episodes"]
    runtime.binding_lifecycle_operations = real
    assert _rebuild(runtime, binding_id, root)["projections"] == ["episodes"]


def test_reactivation_projections_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.instance import binding_removal
    from tests._mvr_default_vault_harness import reopen_runtime

    runtime, binding_id, root, events = _runtime(tmp_path / "runtime", monkeypatch)
    episode_id, question_id = _source(root)
    runtime.remove(binding_id)
    connection = _install_database(monkeypatch)
    real = runtime.require_binding_lifecycle_operations()
    real.rebuild_episodes_projection(root, vault_binding_id="other-binding")
    real.rebuild_standing_questions_projection(root, vault_binding_id="other-binding")
    attempts: list[str] = []

    def fail_questions(path: Path, *, vault_binding_id: str) -> None:
        attempts.append(vault_binding_id)
        assert path == root
        raise RuntimeError("synthetic second projector failure")

    runtime.binding_lifecycle_operations = replace(
        real, rebuild_standing_questions_projection=fail_questions
    )
    with pytest.raises(RuntimeError, match="second projector failure"):
        runtime.reactivate_removed(root)
    sealed = runtime.registry.load().registrations[binding_id]
    assert sealed.extensions["lifecycleState"] == "reactivating"
    journal = binding_removal.BindingReactivationCoordinator(runtime).journal.load()
    assert journal["phase"] == "derived_invalidated"
    assert attempts == [binding_id]
    before_events = dict(events)
    assert connection.db.execute(
        "SELECT vault_binding_id, episode_id FROM episodes ORDER BY 1"
    ).fetchall() == sorted([(binding_id, episode_id), ("other-binding", episode_id)])
    restarted = reopen_runtime(runtime, tmp_path / "runtime", channel=runtime.layout.channel_id)
    restarted.binding_lifecycle_operations = real
    healthy = restarted.recover_reactivation()
    assert healthy is not None and "lifecycleState" not in healthy.extensions
    assert healthy.extensions["contentEpoch"] == 2 and healthy.extensions["rebuildReceiptSha256"]
    assert events == before_events
    assert restarted.recover_reactivation() is None
    for table, identity, value in (
        ("episodes", "episode_id", episode_id),
        ("standing_questions", "question_id", question_id),
    ):
        assert connection.db.execute(
            f"SELECT vault_binding_id, {identity} FROM {table} ORDER BY 1"
        ).fetchall() == sorted([(binding_id, value), ("other-binding", value)])

    # A configured outage remains a refusal even if no projections have yet run.
    restarted.remove(binding_id)

    def outage():
        raise OSError("synthetic database outage")

    monkeypatch.setattr(binding_removal, "_database_configured", lambda: True)
    monkeypatch.setattr("app.db.db.conn_rw", outage)
    with pytest.raises(OSError, match="database outage"):
        restarted.reactivate_removed(root)
    assert (
        restarted.registry.load().registrations[binding_id].extensions["lifecycleState"]
        == "reactivating"
    )
    assert (
        binding_removal.BindingReactivationCoordinator(restarted).journal.load()["phase"]
        == "registered_reactivating"
    )
