"""
Tests for consistency between companion tracking provenance and index event provenance.

Issue #975: companion created_by_instance and index event instance_provenance.instance_id
must agree for the same ingest run — both resolved from the same settings-bundle source.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.ingest.vault_alpha import run_vault_alpha_ingest_paths
from app.outbox.events import emit_index_object_embedded
from app.stores import reset_store_backends


def _write_layout(vault_root: Path) -> None:
    layout_path = vault_root / "⚙️ System" / "vault.layout.md"
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    layout_path.write_text(
        '---\ninclude_folders:\n  - "."\n---\n\nVault layout.\n',
        encoding="utf-8",
    )


@pytest.fixture()
def _mock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv(
        "LLM_MOCK_RESPONSE",
        '{"type":"note","trust":"own","tags":["topic/test"],"confidence":0.95}',
    )
    # Disable companion cooldown so companion is written immediately in tests
    monkeypatch.setenv("COMPANION_CREATE_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("COMPANION_RENAME_COOLDOWN_SECONDS", "0")
    reset_store_backends()


def test_companion_and_index_event_share_instance_provenance(
    tmp_path: Path, _mock_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    For a single ingest run the companion created_by_instance must equal
    the instance_id that would appear in event provenance metadata — both
    supplied from the same settings-bundle configuration.

    This verifies that the ingest consumer and its real outbox producer both
    observe the configured instance while the Event model stays independent of
    the settings runtime.
    """
    bundle = SimpleNamespace(
        instance=SimpleNamespace(id="home", role="master", environment="prod")
    )
    active_bundle = [bundle]
    monkeypatch.setattr(
        "app.ingest.vault_alpha.get_settings_bundle", lambda: bundle, raising=False
    )
    monkeypatch.setattr(
        "app.settings.runtime.get_settings_bundle", lambda: active_bundle[0], raising=False
    )
    outbox_path = tmp_path / "index-outbox.jsonl"
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(outbox_path))

    _write_layout(tmp_path)
    note = tmp_path / "provenance_test.md"
    note.write_text(
        "---\ntitle: Provenance Test Note\n---\n\nBody text for provenance test.",
        encoding="utf-8",
    )

    run_vault_alpha_ingest_paths(
        vault_root=tmp_path,
        paths=[note],
    )

    # Read companion
    companions_dir = tmp_path / "⚙️ System" / "companions"
    written = list(companions_dir.glob("*.md")) if companions_dir.exists() else []
    assert written, "No companion note written"

    from scripts.yaml_roundtrip import load_frontmatter
    fm, _ = load_frontmatter(written[0].read_text(encoding="utf-8"))
    assert isinstance(fm, dict)
    companion_instance = fm.get("created_by_instance", "")

    emit_index_object_embedded(object_id=str(uuid4()))
    active_bundle[0] = SimpleNamespace(
        instance=SimpleNamespace(id="work-laptop", role="satellite", environment="dev")
    )
    emit_index_object_embedded(object_id=str(uuid4()))
    records = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines()]
    index_events = [record for record in records if record.get("event") == "index.object.embedded"]
    event_instances = [record["meta"]["instance_provenance"] for record in index_events]

    assert event_instances[0]["instance_id"] == companion_instance
    assert event_instances[1] == {
        "instance_id": "work-laptop",
        "instance_role": "satellite",
        "environment": "dev",
    }
