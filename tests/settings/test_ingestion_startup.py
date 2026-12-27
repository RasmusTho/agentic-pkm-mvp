"""SETTINGS-01 / SET-1: vault-authored settings take effect at startup or fail loud.

Audit F1: the md→runtime settings pipeline was invoked only by the manual CLI and
CI, so running services silently served pydantic code defaults. These tests drive
the production ingestion entrypoint (``ingest_settings``) — the one the API
lifespan, watcher, and worker call — rather than ``compile_all`` in isolation.

Source: docs/SETTINGS_SPINE/WIRE_SETTINGS_INGESTION.md
"""

from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

import os
from pathlib import Path
import time

import pytest

from app.settings import compiler, runtime
from app.settings.ingestion import (
    STATE_DEGRADED,
    STATE_OK,
    get_settings_ingestion_state,
    ingest_settings,
    reset_settings_ingestion_state,
)
from app.settings.reload_signal import publish_reload_signal
from app.watcher.settings_delta import SettingsSourceDeltaResult, handle_settings_source_delta
from app.watcher.state import WatcherState
import app.watcher.registry as registry
from tests.helpers.vault_settings import initialize_test_vault

pytestmark = pytest.mark.not_pg


def _source_md(log_level: str) -> str:
    return (
        "---\n"
        "uuid: 00000000-0000-0000-0000-0000000000aa\n"
        "title: Global Settings\n"
        "origin: user\n"
        "---\n"
        "## Runtime\n"
        "```yaml settings\n"
        f"log_level: {log_level}\n"
        "```\n"
    )


_INVALID_SOURCE_MD = (
    "---\n"
    "uuid: 00000000-0000-0000-0000-0000000000aa\n"
    "title: Global Settings\n"
    "origin: user\n"
    "---\n"
    "## Runtime\n"
    "```yaml settings\n"
    "log_level: [unterminated\n"
    "```\n"
)


def _select_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Bind a selected vault via VAULT_ROOT and return its @Settings source dir."""
    vault_root = tmp_path / "vault"
    source_dir = vault_root / "@Settings"
    source_dir.mkdir(parents=True)
    monkeypatch.setenv("VAULT_ROOT", str(vault_root))
    monkeypatch.delenv("VAULT_ROOT_DEV", raising=False)
    monkeypatch.delenv("VAULT_ROOT_TEST", raising=False)
    return source_dir


@pytest.fixture
def sandbox_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Select a tmp vault, redirect the runtime projection at a tmp sandbox, and
    reset the in-memory bundle + ingestion state so each test starts clean. Ingestion
    resolves the source dir from the selected vault (VAULT_ROOT), not compiler.VAULT."""
    source_dir = _select_vault(tmp_path, monkeypatch)
    monkeypatch.setenv("SETTINGS_RELOAD_SIGNAL_PATH", str(tmp_path / "settings-reload.json"))
    runtime_dir = tmp_path / "runtime" / "settings"
    monkeypatch.setattr(compiler, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "_CURRENT", None)
    monkeypatch.setattr(runtime, "_SUBSCRIBERS", [])
    reset_settings_ingestion_state()
    try:
        yield source_dir
    finally:
        reset_settings_ingestion_state()


def test_service_startup_loads_vault_settings(sandbox_sources: Path) -> None:
    """Startup ingestion makes get_settings_bundle() see vault values, not code
    defaults, when a vault with settings sources is selected."""
    (sandbox_sources / "global.md").write_text(_source_md("DEBUG"), encoding="utf-8")

    state = ingest_settings(reason="test_startup")

    assert state.state == STATE_OK
    assert state.source == "vault"
    # The vault edit (DEBUG) wins over the pydantic default (INFO): the running
    # service now honors the vault, which is the whole point of F1.
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"


def test_no_vault_boot_loads_defaults_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no vault selected, ingestion reports no_vault on defaults — no error,
    no ./vault fallback, bundle builds from typed defaults (no-vault boot preserved)."""
    monkeypatch.delenv("VAULT_ROOT", raising=False)
    monkeypatch.delenv("VAULT_ROOT_DEV", raising=False)
    monkeypatch.delenv("VAULT_ROOT_TEST", raising=False)
    runtime_dir = tmp_path / "runtime" / "settings"
    monkeypatch.setattr(compiler, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "_CURRENT", None)
    monkeypatch.setattr(runtime, "_SUBSCRIBERS", [])
    monkeypatch.chdir(tmp_path)
    reset_settings_ingestion_state()

    state = ingest_settings(reason="test_no_vault")

    assert state.state == "no_vault"
    assert state.source == "defaults"
    assert state.error is None
    assert runtime.get_settings_bundle().global_.log_level == "INFO"  # typed default
    assert not (tmp_path / "vault").exists()
    reset_settings_ingestion_state()


def test_settings_edit_reloads_bundle(sandbox_sources: Path) -> None:
    """Editing a settings source while running updates the effective bundle within
    one watcher-tick reload, via the existing settings.changed bus."""
    source = sandbox_sources / "global.md"
    source.write_text(_source_md("DEBUG"), encoding="utf-8")
    ingest_settings(reason="test_startup")
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"

    # Operator edits the source file; the watcher tick routes it through the
    # production source-delta path.
    source.write_text(_source_md("WARNING"), encoding="utf-8")
    result = handle_settings_source_delta(rel_path=Path("@Settings/global.md"))

    assert result.is_source is True
    assert result.reloaded is True
    assert runtime.get_settings_bundle().global_.log_level == "WARNING"


def test_invalid_settings_degrade_loud(sandbox_sources: Path) -> None:
    """An invalid edit degrades to the last-valid bundle and surfaces
    settings.state=degraded_last_valid; code defaults are never substituted while a
    last-valid bundle exists."""
    source = sandbox_sources / "global.md"
    source.write_text(_source_md("DEBUG"), encoding="utf-8")
    ingest_settings(reason="test_startup")
    assert get_settings_ingestion_state().state == STATE_OK

    # Break the source: invalid YAML.
    source.write_text(_INVALID_SOURCE_MD, encoding="utf-8")
    result = handle_settings_source_delta(rel_path=Path("@Settings/global.md"))

    assert result.is_source is True
    assert result.reloaded is False
    state = get_settings_ingestion_state()
    assert state.state == STATE_DEGRADED
    assert state.error
    # Last-valid bundle is preserved — NOT reset to the code default.
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"


def test_tts_provenance_follows_compatibility_source_and_retained_last_valid(
    sandbox_sources: Path,
) -> None:
    """The selected legacy-compatible source, not a repo path, owns TTS explain."""
    source = sandbox_sources / "tts.md"
    source.write_text(
        "# TTS\n\n```yaml settings\nvoices:\n  sv: sv_SE-nst-medium\n```\n",
        encoding="utf-8",
    )

    assert ingest_settings(reason="compat_tts_source").tts_origin == "vault-shared"

    source.write_text(
        "# TTS\n\n```yaml settings\nfallback_policy: unsupported\n```\n",
        encoding="utf-8",
    )
    state = ingest_settings(reason="invalid_tts_source")

    assert state.state == STATE_DEGRADED
    assert state.tts_origin == "vault-shared"


def test_tts_provenance_survives_a_cross_process_degraded_signal(
    sandbox_sources: Path,
) -> None:
    source = sandbox_sources / "tts.md"
    source.write_text(
        "# TTS\n\n```yaml settings\nvoices:\n  sv: sv_SE-nst-medium\n```\n",
        encoding="utf-8",
    )
    loaded = ingest_settings(reason="valid_tts_generation")
    assert loaded.tts_origin == "vault-shared"

    publish_reload_signal(
        state=STATE_DEGRADED,
        source="vault",
        loaded_at=loaded.loaded_at,
        error="invalid replacement generation",
    )

    state = get_settings_ingestion_state()

    assert state.state == STATE_DEGRADED
    assert state.tts_origin == "vault-shared"


def test_late_specialized_validation_keeps_prior_projection_for_fresh_process(
    sandbox_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad specialised source cannot publish a partial generic projection."""
    global_source = sandbox_sources / "global.md"
    global_source.write_text(_source_md("DEBUG"), encoding="utf-8")
    assert ingest_settings(reason="valid_projection").state == STATE_OK

    # ``global.md`` would compile to WARNING, but malformed watcher frontmatter
    # fails only in the specialised loader, after generic settings are hydrated.
    global_source.write_text(_source_md("WARNING"), encoding="utf-8")
    (sandbox_sources / "watchers.md").write_text(
        "---\nauto_run: [unterminated\n---\n# Watcher settings\n",
        encoding="utf-8",
    )
    result = handle_settings_source_delta(rel_path=Path("@Settings/watchers.md"))

    assert result.reloaded is False
    assert get_settings_ingestion_state().state == STATE_DEGRADED
    # Simulate a fresh service process with no in-memory last-valid bundle.  It
    # reads the previously published complete projection, not the partial WARNING
    # generic file from the failed compilation attempt.
    monkeypatch.setattr(runtime, "_CURRENT", None)
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"


def test_watcher_degraded_signal_does_not_give_fresh_process_a_last_valid_bundle(
    sandbox_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared watcher signal cannot manufacture this process's bundle history."""
    source = sandbox_sources / "global.md"
    source.write_text(_source_md("DEBUG"), encoding="utf-8")
    ingest_settings(reason="watcher_valid")
    source.write_text(_INVALID_SOURCE_MD, encoding="utf-8")
    handle_settings_source_delta(rel_path=Path("@Settings/global.md"))

    # Simulate an API restart: it has no last-valid projection and therefore
    # correctly lands on invalid_sources/defaults for the broken source.
    monkeypatch.setattr(runtime, "_CURRENT", None)
    reset_settings_ingestion_state()
    fresh = ingest_settings(reason="api_restart")

    assert fresh.state == "invalid_sources"
    assert get_settings_ingestion_state().state == "invalid_sources"


def test_selected_vault_compiles_watcher_policy_from_that_same_vault(
    sandbox_sources: Path, tmp_path: Path
) -> None:
    """Specialized watcher loading must not fall back to an unscoped vault."""
    (sandbox_sources / "watchers.md").write_text(
        "---\nauto_run:\n  auto_exec_default: false\n---\n# Watcher settings\n",
        encoding="utf-8",
    )
    runtime_dir = tmp_path / "runtime" / "settings"
    original_runtime = compiler.RUNTIME
    try:
        compiler.RUNTIME = runtime_dir
        compiler.compile_all(vault_dir=sandbox_sources)
    finally:
        compiler.RUNTIME = original_runtime

    assert "auto_exec_default: false" in (runtime_dir / "watchers.yaml").read_text(
        encoding="utf-8"
    )


def test_non_source_delta_is_ignored(sandbox_sources: Path) -> None:
    """A non-settings file change is not treated as a settings source reload."""
    result = handle_settings_source_delta(rel_path=Path("notes/some-note.md"))
    assert result.is_source is False
    assert result.reloaded is False


def test_selected_dev_channel_vault_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A channel-specific binding is a selected vault, not a no-vault boot."""
    vault_root = tmp_path / "dev-vault"
    source_dir = vault_root / "@Settings"
    source_dir.mkdir(parents=True)
    (source_dir / "global.md").write_text(_source_md("DEBUG"), encoding="utf-8")
    runtime_dir = tmp_path / "runtime" / "settings"
    monkeypatch.setenv("PKM_ENVIRONMENT", "dev")
    monkeypatch.setenv("VAULT_ROOT_DEV", str(vault_root))
    monkeypatch.delenv("VAULT_ROOT", raising=False)
    monkeypatch.setenv("SETTINGS_RELOAD_SIGNAL_PATH", str(tmp_path / "settings-reload.json"))
    monkeypatch.setattr(compiler, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "_CURRENT", None)
    reset_settings_ingestion_state()

    state = ingest_settings(reason="test_dev_channel")

    assert state.state == STATE_OK
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"


def test_agents_subtree_is_a_settings_source(sandbox_sources: Path) -> None:
    """An agent override alone must trigger ingestion (compiler supports it)."""
    agents_dir = sandbox_sources / "agents"
    agents_dir.mkdir()
    (agents_dir / "custom.md").write_text(
        "## Runtime\n```yaml settings\nenabled: true\n```\n", encoding="utf-8"
    )

    state = ingest_settings(reason="test_agents_only")

    assert state.state == STATE_OK
    assert runtime.get_settings_bundle().agents["custom"] == {"enabled": True}


def test_watcher_signal_reloads_another_process_projection(
    sandbox_sources: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watcher signal makes a separately cached service rebuild from vault md."""
    source = sandbox_sources / "global.md"
    source.write_text(_source_md("DEBUG"), encoding="utf-8")
    ingest_settings(reason="api_startup")
    source.write_text(_source_md("WARNING"), encoding="utf-8")
    handle_settings_source_delta(rel_path=Path("@Settings/global.md"))

    # Simulate API/worker's independent process-local runtime projection/cache.
    other_runtime = tmp_path / "other-runtime" / "settings"
    monkeypatch.setattr(compiler, "RUNTIME", other_runtime)
    monkeypatch.setattr(runtime, "RUNTIME", other_runtime)
    monkeypatch.setattr(runtime, "_CURRENT", None)
    monkeypatch.setattr(runtime, "_LAST_EXTERNAL_SIGNAL_GENERATION", None)

    assert runtime.get_settings_bundle().global_.log_level == "WARNING"


def test_registry_watcher_routes_settings_sources_outside_note_scope(
    sandbox_sources: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production registry scan reloads @Settings even under a narrowed scope."""
    initialize_test_vault(sandbox_sources.parent)
    source = sandbox_sources / "global.md"
    source.write_text(_source_md("DEBUG"), encoding="utf-8")
    notes_dir = sandbox_sources.parent / "Notes"
    notes_dir.mkdir()
    (notes_dir / "note.md").write_text("# note\n", encoding="utf-8")
    config_path = tmp_path / "watchers.yaml"
    config_path.write_text(
        "watchers:\n  - name: panel\n    scope_glob: 'Notes/**'\n    emit_event: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(sandbox_sources.parent))
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "Notes/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "watcher-state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    cfg = registry.load_registry_config(config_path)
    state = WatcherState()

    summary = registry._run_spec_tick(cfg, cfg.specs[0], state, now=time.time(), ingest_changed_payload=observed_ingest_payload())
    assert summary.get("settings_source_reloads_in_tick") == 1
    assert runtime.get_settings_bundle().global_.log_level == "DEBUG"

    source.write_text(_source_md("WARNING"), encoding="utf-8")
    time.sleep(0.02)
    registry._run_spec_tick(cfg, cfg.specs[0], state, now=time.time(), ingest_changed_payload=observed_ingest_payload())

    assert runtime.get_settings_bundle().global_.log_level == "WARNING"


def test_registry_watcher_does_not_emit_settings_sources_as_vault_content(
    sandbox_sources: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control markdown reloads once but never enters ingest/panel business flows."""
    initialize_test_vault(sandbox_sources.parent)
    (sandbox_sources / "global.md").write_text(_source_md("DEBUG"), encoding="utf-8")
    config_path = tmp_path / "watchers.yaml"
    config_path.write_text(
        "watchers:\n  - name: ingest\n    scope_glob: '@Settings/**'\n"
        "    emit_event: 'ingest.vault.changed'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(sandbox_sources.parent))
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "@Settings/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "watcher-state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))

    cfg = registry.load_registry_config(config_path)
    summary = registry._run_spec_tick(cfg, cfg.specs[0], WatcherState(), now=time.time(), ingest_changed_payload=observed_ingest_payload())

    assert summary.get("settings_source_reloads_in_tick") == 1
    assert summary["changed_in_tick"] == 0
    assert summary["emitted_in_tick"] == 0


def test_registry_watcher_coalesces_canonical_and_legacy_source_reload(
    sandbox_sources: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One bundle reload observes both source roots and preserves retry on failure."""
    vault_root = sandbox_sources.parent
    initialize_test_vault(vault_root)
    (vault_root / "settings" / "global.md").write_text(
        _source_md("ERROR"), encoding="utf-8"
    )
    (sandbox_sources / "global.md").write_text(_source_md("DEBUG"), encoding="utf-8")
    (vault_root / "Notes").mkdir()
    config_path = tmp_path / "watchers.yaml"
    config_path.write_text(
        "watchers:\n  - name: panel\n    scope_glob: 'Notes/**'\n    emit_event: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "Notes/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "watcher-state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    cfg = registry.load_registry_config(config_path)
    state = WatcherState()
    attempted_paths: list[Path] = []

    def reload_settings(
        *, rel_path: Path, vault_root: Path | None = None
    ) -> SettingsSourceDeltaResult:
        assert vault_root == sandbox_sources.parent
        attempted_paths.append(rel_path)
        if len(attempted_paths) == 1:
            return SettingsSourceDeltaResult(
                is_source=True,
                reloaded=False,
                errors=("temporary settings ingest failure",),
            )
        return SettingsSourceDeltaResult(is_source=True, reloaded=True)

    monkeypatch.setattr(registry, "handle_settings_source_delta", reload_settings)

    failed = registry._run_spec_tick(cfg, cfg.specs[0], state, now=time.time(), ingest_changed_payload=observed_ingest_payload())

    assert len(attempted_paths) == 1
    assert failed.get("settings_source_reloads_in_tick") is None
    assert state.file_entry("settings/global.md") is None
    assert state.file_entry("@Settings/global.md") is None

    recovered = registry._run_spec_tick(cfg, cfg.specs[0], state, now=time.time(), ingest_changed_payload=observed_ingest_payload())

    assert len(attempted_paths) == 2
    assert recovered.get("settings_source_reloads_in_tick") == 1
    assert state.file_entry("settings/global.md") is not None
    assert state.file_entry("@Settings/global.md") is not None


def test_registry_watcher_retries_source_changed_during_coalesced_reload(
    sandbox_sources: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source changed after reload start is not acknowledged by that reload."""
    vault_root = sandbox_sources.parent
    initialize_test_vault(vault_root)
    (vault_root / "settings" / "global.md").write_text(
        _source_md("ERROR"), encoding="utf-8"
    )
    legacy_source = sandbox_sources / "global.md"
    legacy_source.write_text(_source_md("DEBUG"), encoding="utf-8")
    snapshot_mtime = 50.0
    for source_path in (vault_root / "settings" / "global.md", legacy_source):
        os.utime(source_path, (snapshot_mtime, snapshot_mtime))
    (vault_root / "Notes").mkdir()
    config_path = tmp_path / "watchers.yaml"
    config_path.write_text(
        "watchers:\n  - name: panel\n    scope_glob: 'Notes/**'\n    emit_event: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_root))
    monkeypatch.setenv("WATCHER_SCOPE_GLOB", "Notes/**")
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "watcher-state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    cfg = registry.load_registry_config(config_path)
    state = WatcherState()
    attempted_paths: list[Path] = []
    reload_clock = [100.0]
    changed_rel: Path | None = None

    monkeypatch.setattr(registry.time, "time", lambda: reload_clock[0])

    def reload_settings(
        *, rel_path: Path, vault_root: Path | None = None
    ) -> SettingsSourceDeltaResult:
        assert vault_root == sandbox_sources.parent
        attempted_paths.append(rel_path)
        if len(attempted_paths) == 1:
            changed_source = (
                sandbox_sources.parent / "settings" / "global.md"
                if rel_path.parts[0] == "@Settings"
                else legacy_source
            )
            changed_source.write_text(_source_md("WARNING"), encoding="utf-8")
            os.utime(changed_source, (snapshot_mtime, snapshot_mtime))
            nonlocal changed_rel
            changed_rel = changed_source.relative_to(sandbox_sources.parent)
        return SettingsSourceDeltaResult(is_source=True, reloaded=True)

    monkeypatch.setattr(registry, "handle_settings_source_delta", reload_settings)

    first = registry._run_spec_tick(cfg, cfg.specs[0], state, now=0.0, ingest_changed_payload=observed_ingest_payload())

    assert first.get("settings_source_reloads_in_tick") == 1
    assert changed_rel is not None
    assert state.file_entry(str(changed_rel)) is None

    reload_clock[0] = 200.0
    second = registry._run_spec_tick(cfg, cfg.specs[0], state, now=1.0, ingest_changed_payload=observed_ingest_payload())

    assert len(attempted_paths) == 2
    assert second.get("settings_source_reloads_in_tick") == 1
    assert state.file_entry("settings/global.md") is not None
    assert state.file_entry("@Settings/global.md") is not None
