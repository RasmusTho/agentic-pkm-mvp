from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

from pathlib import Path
from textwrap import dedent

import pytest

import app.watcher.registry as registry
from scripts.yaml_roundtrip import load_frontmatter
from tests.helpers.vault_settings import initialize_test_vault

pytestmark = pytest.mark.not_pg


def _write_config(path: Path) -> None:
    path.write_text(
        dedent(
            """\
            version: 1
            watchers:
              - name: panel
                scope_glob: "${VAULT_INBOX_DIR_REL}/**"
                debounce_ms: 0
                rate_limit_per_min: 120
                emit_event: "panel.scan.requested"
            """
        ),
        encoding="utf-8",
    )


def _write_note(path: Path, frontmatter: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")


def _write_watchers_settings(vault_root: Path, auto_exec_default: str) -> None:
    settings_dir = vault_root / "@Settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "watchers.md").write_text(
        dedent(
            f"""\
            ---
            auto_run:
              auto_exec_env: WATCHER_AUTO_EXEC
              auto_exec_default: {auto_exec_default}
              allowed_actions:
                - promote.evergreen
            ---
            # Watcher Settings
            """
        ),
        encoding="utf-8",
    )


def test_registry_panel_policy_skips_never_and_counts_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    inbox = vault_root / "📥 Inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    candidate = inbox / "candidate.md"
    _write_note(
        candidate,
        "title: Candidate",
        "%% AI:Start %%\n- [ ] Do thing\n%% AI:End %%",
    )

    never = inbox / "never.md"
    _write_note(
        never,
        "title: Never\nai_panel_auto_run: never",
        "%% AI:Start %%\n- [ ] Do thing\n%% AI:End %%",
    )

    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "📥 Inbox/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WATCHER_AUTO_EXEC", "1")
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    original_process = registry._process_panel_note

    def spy_process(*, vault_root, rel_path, outbox_path, state, action_mappings):
        processed.append(str(rel_path))
        return original_process(
            vault_root=vault_root,
            rel_path=rel_path,
            outbox_path=outbox_path,
            state=state,
            action_mappings=action_mappings,
        )

    monkeypatch.setattr(registry, "_process_panel_note", spy_process)

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert "📥 Inbox/candidate.md" in processed
    assert "📥 Inbox/never.md" not in processed
    assert int(summary.get("panel_candidates", 0)) >= 1
    assert summary.get("panel_skipped_policy") == 1


def test_registry_panel_policy_rejects_create_once_source_before_emit_or_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    source = vault_root / "Sources" / "panel-source.md"
    _write_note(
        source,
        "uuid: source-panel",
        "%% AI:Start %%\n- [x] Do thing\n%% AI:End %%",
    )
    concurrent = "Concurrent human source snapshot\n"
    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "Sources/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WATCHER_AUTO_EXEC", "1")
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    real_class_policy = registry.watcher_panel_writeback_allowed

    def interleave_before_class_boundary(
        relative_path: Path,
        **kwargs: object,
    ) -> bool:
        if relative_path == Path("Sources/panel-source.md"):
            source.write_text(concurrent, encoding="utf-8")
        return real_class_policy(relative_path, **kwargs)

    monkeypatch.setattr(
        registry,
        "watcher_panel_writeback_allowed",
        interleave_before_class_boundary,
    )
    monkeypatch.setattr(
        registry,
        "_process_panel_note",
        lambda **kwargs: processed.append(str(kwargs["rel_path"])),
    )

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert processed == []
    assert summary.get("panel_candidates") == 0
    assert summary.get("panel_skipped_policy") == 1
    assert summary.get("emitted_in_tick") == 0
    assert source.read_text(encoding="utf-8") == concurrent


def test_registry_panel_policy_rejects_symlinked_source_before_emit_or_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    target = vault_root / "Sources" / "panel-source.md"
    _write_note(
        target,
        "uuid: source-panel",
        "%% AI:Start %%\n- [x] Do thing\n%% AI:End %%",
    )
    alias = vault_root / "Notes" / "source-alias.md"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(Path("..") / "Sources" / target.name)
    concurrent = "Concurrent human source snapshot\n"
    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "Notes/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WATCHER_AUTO_EXEC", "1")
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    real_class_policy = registry.watcher_panel_writeback_allowed

    def interleave_before_class_boundary(
        relative_path: Path,
        **kwargs: object,
    ) -> bool:
        if relative_path == Path("Notes/source-alias.md"):
            target.write_text(concurrent, encoding="utf-8")
        return real_class_policy(relative_path, **kwargs)

    monkeypatch.setattr(
        registry,
        "watcher_panel_writeback_allowed",
        interleave_before_class_boundary,
    )
    monkeypatch.setattr(
        registry,
        "_process_panel_note",
        lambda **kwargs: processed.append(str(kwargs["rel_path"])),
    )

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert processed == []
    assert summary.get("panel_candidates") == 0
    assert summary.get("panel_skipped_policy") == 1
    assert summary.get("emitted_in_tick") == 0
    assert target.read_text(encoding="utf-8") == concurrent
    assert alias.read_text(encoding="utf-8") == concurrent


def test_registry_panel_auto_exec_disabled_skips_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    inbox = vault_root / "📥 Inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    candidate = inbox / "candidate.md"
    _write_note(
        candidate,
        "title: Candidate",
        "%% AI:Start %%\n- [ ] Do thing\n%% AI:End %%",
    )

    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "📥 Inbox/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WATCHER_AUTO_EXEC", "0")
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    monkeypatch.setattr(registry, "_process_panel_note", lambda **_: processed.append("called"))

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert processed == []
    assert int(summary.get("panel_candidates", 0)) >= 1
    assert int(summary.get("panel_skipped_auto_exec", 0)) == int(summary.get("panel_candidates", 0))

    frontmatter, _ = load_frontmatter(candidate.read_text(encoding="utf-8"))
    assert not str(frontmatter.get("uuid") or "").strip()


def test_registry_panel_auto_exec_defaults_enabled_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    inbox = vault_root / "📥 Inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    candidate = inbox / "candidate.md"
    _write_note(
        candidate,
        "title: Candidate",
        "%% AI:Start %%\n- [ ] Do thing\n%% AI:End %%",
    )

    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "📥 Inbox/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("WATCHER_AUTO_EXEC", raising=False)
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    monkeypatch.setattr(registry, "_process_panel_note", lambda **_: processed.append("called"))

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert processed == ["called"]
    assert summary.get("panel_candidates") == 1
    assert summary.get("panel_skipped_auto_exec") == 0


def test_registry_panel_settings_default_false_disables_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_root = tmp_path / "vault"
    initialize_test_vault(vault_root)
    inbox = vault_root / "📥 Inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    _write_watchers_settings(vault_root, "false")

    candidate = inbox / "candidate.md"
    _write_note(
        candidate,
        "title: Candidate",
        "%% AI:Start %%\n- [ ] Do thing\n%% AI:End %%",
    )

    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "📥 Inbox/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("WATCHER_AUTO_EXEC", raising=False)
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    processed: list[str] = []
    monkeypatch.setattr(registry, "_process_panel_note", lambda **_: processed.append("called"))

    summaries = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    summary = summaries["panel"]

    assert processed == []
    assert int(summary.get("panel_candidates", 0)) >= 1
    assert int(summary.get("panel_skipped_auto_exec", 0)) == int(summary.get("panel_candidates", 0))
