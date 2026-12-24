"""Finite watcher observations and replaceable feature interpretation for #6918."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.cli.watcher import observed_ingest_payload, question_observation_operations
from app.episode_debrief.evidence import commitment_content_fingerprint
from app.episode_debrief import store as debrief_store
from app.events.types import INGEST_VAULT_CHANGED
from app.watcher import registry, vault_watcher
from app.watcher.state import WatcherState
from scripts.yaml_roundtrip import load_frontmatter


def _note(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _source(root: Path) -> Path:
    return _note(root, "Inbox/source.md", "---\nscope: work\nkind: commitment\nstate: next\n---\n\nA source.\n")


def _tick(root: Path, snapshot: Path, operations):
    return vault_watcher.run_watcher_tick(
        vault_root=root, snapshot_path=snapshot, skip_panel=True,
        emit_only=False, dry_run=False, max_notes=50, force=False,
        outbox_path=snapshot.parent / "events.jsonl", question_operations=operations,
    )[0]


def _artifact(payload: dict, monkeypatch: pytest.MonkeyPatch):
    # Exercise the unchanged debrief consumer with the emitted wire payload.
    conn = MagicMock()
    cursor = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ({"payload": {**payload, "object_id": "synthetic-id"}},)
    monkeypatch.setattr(debrief_store, "conn_rw", lambda: conn)
    return debrief_store.resolve_synthesis_artifact(
        "vault.activity:00000000-0000-0000-0000-000000000001",
        vault_binding_id="synthetic-binding", vault_root=Path("/synthetic"),
    )


def _assert_no_forbidden_edges(graph, forbidden: dict[str, tuple[str, ...]]) -> None:
    for importer, providers in forbidden.items():
        for provider in providers:
            assert not graph.get_import_details(importer=importer, imported=provider), (
                f"forbidden import: {importer} -> {provider}"
            )


def test_watcher_observations_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp

    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    forbidden = {
        "app.watcher.registry": ("app.episode_debrief.evidence",),
        "app.watcher.vault_watcher": (
            "app.expansion.create", "app.standing_questions.evidence_matching",
            "app.standing_questions.projection", "app.standing_questions.question_store",
            "app.standing_questions.watcher_observations",
        ),
    }
    _assert_no_forbidden_edges(graph, forbidden)
    for importer, providers in forbidden.items():
        module = registry if importer == "app.watcher.registry" else vault_watcher
        source = Path(module.__file__).read_text(encoding="utf-8")
        for provider in providers:
            assert provider not in source

    fixture = tmp_path / "import-fixture" / "observation_fixture"
    (fixture / "nested").mkdir(parents=True)
    for name in ("__init__.py", "nested/__init__.py", "consumer.py"):
        (fixture / name).write_text("", encoding="utf-8")
    for name, source in {
        "qualified.py": "import observation_fixture.consumer as consumer\n",
        "fromlist.py": "from observation_fixture import consumer\n",
        "nested/relative.py": "from .. import consumer\n",
    }.items():
        (fixture / name).write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(fixture.parent))
    injected = grimp.build_graph("observation_fixture", cache_dir=None)
    for module in ("qualified", "fromlist", "nested.relative"):
        with pytest.raises(AssertionError, match="forbidden import"):
            _assert_no_forbidden_edges(injected, {
                f"observation_fixture.{module}": ("observation_fixture.consumer",),
            })

    root = tmp_path / "vault"
    source = _source(root)
    question = _note(root, "questions/sq-example.md", "---\nscope: work\n---\nQuestion\n")
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    operations = question_observation_operations()
    observations = vault_watcher._observe_changed_files(root, [source, question])
    candidates, sources = operations.tick_inputs(root, observations)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert (candidate.artifact_ref, candidate.provenance_ref, candidate.source_stream) == (
        "vault://Inbox/source.md", "outbox://ingest.vault.changed/vault://Inbox/source.md",
        "ingest.vault.changed",
    )
    assert (candidate.scope, candidate.raw_bytes, candidate.content_hash) == ("work", raw, digest)
    aliases = (candidate.artifact_ref, candidate.provenance_ref, f"content://sha256/{digest}")
    assert all(sources[key] is sources[aliases[0]] for key in aliases)
    assert sources[aliases[0]].raw_bytes == raw
    assert operations.is_note_path(question, vault_root=root)
    assert not operations.is_note_path(source, vault_root=root)

    monkeypatch.setenv("WATCHER_RUN_LOG_PATH", str(tmp_path / "runs.jsonl"))
    monkeypatch.setattr(vault_watcher, "runtime_database_is_named", lambda *_: False)
    monkeypatch.setattr(vault_watcher, "run_vault_alpha_ingest_paths",
                        lambda *_a, **_kw: SimpleNamespace(ingested=1, errors=0))
    ticks = []

    def tick(**kwargs):
        ticks.append(kwargs["candidates"])
        return SimpleNamespace(
            matching=SimpleNamespace(attached=0),
            refresh=SimpleNamespace(refresh_candidates=(), drafted=(), deferred_pending_review=()),
        )

    baseline = replace(operations, run_tick=tick)
    first = _tick(root, tmp_path / "base.json", baseline)
    calls = []

    def substitute(vault_root, observed):
        # An independent provider for this fixture; it does not call the
        # production question interpreter or alter the watcher.
        from app.expansion.create import SourceInput
        from app.standing_questions.evidence_matching import CandidateArtifact

        calls.append(observed)
        candidates, sources = [], {}
        for path, data in observed:
            relative = path.relative_to(vault_root)
            if relative != Path("Inbox/source.md"):
                continue
            text = data.decode("utf-8")
            fields, _ = load_frontmatter(text)
            digest = hashlib.sha256(data).hexdigest()
            artifact = f"vault://{relative.as_posix()}"
            provenance = f"outbox://ingest.vault.changed/{artifact}"
            candidates.append(CandidateArtifact(
                artifact_ref=artifact, provenance_ref=provenance,
                source_stream="ingest.vault.changed", scope=fields["scope"],
                content=text, raw_bytes=data, content_hash=digest,
            ))
            source = SourceInput(object_id=provenance, note_path=relative.as_posix(),
                                 text=text, review_state="reviewed", raw_bytes=data)
            for key in (artifact, provenance, f"content://sha256/{digest}"):
                sources[key] = source
        return candidates, sources

    replacement = replace(baseline, tick_inputs=substitute)
    swapped_candidates, swapped_sources = substitute(root, observations)
    assert swapped_candidates == candidates and swapped_sources == sources
    second = _tick(root, tmp_path / "replacement.json", replacement)
    assert calls and isinstance(calls[0], tuple)
    assert ticks[0] == ticks[1] == candidates
    assert first["changed"] == second["changed"] == 2

    events = []
    monkeypatch.setattr(registry, "_has_db_outbox_env", lambda: False)
    monkeypatch.setattr(registry, "append_jsonl_outbox_event",
                        lambda _path, event, **_kw: events.append(event))
    spec = registry.WatcherSpec("synthetic", "**/*.md", 0, 100, INGEST_VAULT_CHANGED)
    from app.cli import watcher as watcher_cli

    cfg = SimpleNamespace(
        enable=True, vault_path=root, scope_glob="**/*.md", specs=[spec],
        config_path=tmp_path / "watchers.yaml", outbox_path=tmp_path / "outbox",
        stop_file=tmp_path / "stop", tick_sleep_seconds=1,
    )
    composed = {}
    monkeypatch.setattr(watcher_cli, "configure_json_logging", lambda: None)
    monkeypatch.setattr(watcher_cli, "_validate_settings_or_exit", lambda: None)
    monkeypatch.setattr(watcher_cli, "load_registry_config", lambda _path: cfg)
    monkeypatch.setattr(watcher_cli, "run_registry_forever", lambda _path, **kw: composed.update(kw))
    assert watcher_cli.watcher_run.callback is not None
    watcher_cli.watcher_run.callback(cfg.config_path, max_ticks=1)
    assert composed["ingest_changed_payload"].func is observed_ingest_payload().func
    for _ in (baseline, replacement):
        registry._emit_watch_event(
            spec=spec, cfg=SimpleNamespace(), outbox_path=tmp_path / "outbox",
            vault_root=root, rel_path=Path("Inbox/source.md"), mtime=12.0, content_hash=digest,
            state=WatcherState(), required_db=False, ingest_changed_payload=composed["ingest_changed_payload"],
        )
    payload = events[0]["payload"]
    assert events[1]["payload"] == payload
    fields, body = load_frontmatter(raw.decode())
    fingerprint = commitment_content_fingerprint(fields, body)
    assert payload == {
        "vault_path": str(source), "relative_path": "Inbox/source.md", "mtime": 12.0,
        "hash": digest, "watcher": "synthetic",
        "extensions": {"episode_debrief_content_fingerprint": fingerprint},
    }
    artifact = _artifact(payload, monkeypatch)
    assert _artifact(events[1]["payload"], monkeypatch) == artifact
    assert (artifact.content_hash, artifact.content_fingerprint, artifact.observed_at) == (
        digest, fingerprint, 12.0,
    )


def test_watcher_observations_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "vault"
    source = _source(root)
    malformed = _note(root, "Inbox/bad.md", "---\nscope: [\n---\nBad metadata\n")
    unscoped = _note(root, "Inbox/unscoped.md", "---\nkind: note\n---\nNo scope\n")
    question = _note(root, "questions/sq-self.md", "---\nscope: work\n---\nQuestion\n")
    outside = _note(tmp_path, "outside.md", "---\nscope: work\n---\nOutside\n")
    (root / "alias.md").symlink_to(question)
    (root / "escape.md").symlink_to(outside)
    operations = question_observation_operations()
    observed = vault_watcher._observe_changed_files(
        root, [source, malformed, unscoped, question, root / "alias.md", root / "escape.md"]
    )
    assert all(path != outside for path, _raw in observed)
    candidates, sources = operations.tick_inputs(root, observed)
    assert [item.artifact_ref for item in candidates] == ["vault://Inbox/source.md"]
    assert all("questions/" not in key for key in sources)
    assert not operations.is_note_path(outside, vault_root=root)

    # Replayed persisted references must obey the same self and vault fences.
    monkeypatch.setattr("app.standing_questions.watcher_observations.iter_question_notes", lambda _root: [
        ("questions/sq-self.md", {"evidence": [
            {"artifact_ref": "vault://questions/sq-self.md", "provenance_ref": "self"},
            {"artifact_ref": "vault://alias.md", "provenance_ref": "alias"},
            {"artifact_ref": "vault://../outside.md", "provenance_ref": "outside"},
            {"artifact_ref": "vault://Inbox/source.md", "provenance_ref": "retained"},
        ]})
    ])
    _, replay_sources = operations.tick_inputs(root, ())
    assert "retained" in replay_sources
    assert not {"self", "alias", "outside"} & replay_sources.keys()

    fingerprint = observed_ingest_payload()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    source.write_text("changed after observation", encoding="utf-8")
    stale = fingerprint(vault_root=root, relative_path=Path("Inbox/source.md"), mtime=1.0,
                        content_hash=digest, watcher="synthetic")
    missing = fingerprint(vault_root=root, relative_path=Path("missing.md"), mtime=1.0,
                          content_hash=digest, watcher="synthetic")
    assert "extensions" not in stale and "extensions" not in missing

    # A missing questions directory is empty, and a duplicate tick does not
    # run the feature again or write a new draft.
    question.unlink()
    (root / "alias.md").unlink()
    question.parent.rmdir()
    source.write_bytes(b"---\nscope: work\n---\nA source.\n")
    monkeypatch.setattr("app.standing_questions.watcher_observations.iter_question_notes",
                        lambda _root: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setenv("WATCHER_RUN_LOG_PATH", str(tmp_path / "runs.jsonl"))
    monkeypatch.setattr(vault_watcher, "runtime_database_is_named", lambda *_: False)
    monkeypatch.setattr(vault_watcher, "run_vault_alpha_ingest_paths",
                        lambda *_a, **_kw: SimpleNamespace(ingested=1, errors=0))
    with pytest.raises(ValueError, match="question observation operations"):
        _tick(root, tmp_path / "missing.json", None)
    assert not (tmp_path / "missing.json").exists()
    assert not (tmp_path / "events.jsonl").exists()
    calls = []
    def tick(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(matching=SimpleNamespace(attached=0),
            refresh=SimpleNamespace(refresh_candidates=(), drafted=(), deferred_pending_review=()))
    operations = replace(operations, run_tick=tick)
    first = _tick(root, tmp_path / "state.json", operations)
    again = _tick(root, tmp_path / "state.json", operations)
    assert first["changed"] > 0 and again["changed"] == 0
    assert len(calls) == 1

    # Duplicate delivery of an accepted registry observation cannot emit twice.
    events = []
    monkeypatch.setattr(registry, "_db_outbox_required", lambda: False)
    monkeypatch.setattr(registry, "_has_db_outbox_env", lambda: False)
    monkeypatch.setattr(registry, "append_jsonl_outbox_event",
                        lambda _path, event, **_kw: events.append(event))
    from tests.watcher.test_registry_incremental_scan import _make_cfg
    cfg, spec, vault = _make_cfg(tmp_path / "registry", max_files=100)
    spec.emit_event = INGEST_VAULT_CHANGED
    registry_source = _source(vault)
    state = WatcherState()
    digest = hashlib.sha256(registry_source.read_bytes()).hexdigest()
    with pytest.raises(RuntimeError, match="fingerprint interpretation"):
        registry.ingest_vault_changed_payload(
            vault_root=vault, relative_path=Path("Inbox/source.md"), mtime=1.0,
            content_hash=digest, watcher="synthetic",
        )
    with pytest.raises(RuntimeError, match="payload interpretation"):
        registry._emit_changed_entry(
            cfg=cfg, spec=spec, state=state, summary={},
            entry=registry.ChangedEntry(Path("Inbox/source.md"), 1.0, digest), now=10.0,
            panel_auto_exec_enabled=False, action_mappings={}, process_panel_notes_inline=False,
        )
    spec.emit_event = "custom.vault.changed"
    with pytest.raises(RuntimeError, match="payload interpretation"):
        registry._emit_changed_entry(
            cfg=cfg, spec=spec, state=state, summary={},
            entry=registry.ChangedEntry(Path("Inbox/source.md"), 1.0, digest), now=10.0,
            panel_auto_exec_enabled=False, action_mappings={}, process_panel_notes_inline=False,
        )
    spec.emit_event = INGEST_VAULT_CHANGED
    assert state.file_entry("Inbox/source.md") is None and not events
    kwargs = dict(allow_source_writeback=False, ingest_changed_payload=fingerprint)
    first = registry._run_spec_tick(cfg, spec, state, now=10.0, **kwargs)
    second = registry._run_spec_tick(cfg, spec, state, now=11.0, **kwargs)
    assert first["emitted_in_tick"] == 1 and second["emitted_in_tick"] == 0
    assert len(events) == 1
