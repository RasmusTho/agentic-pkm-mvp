from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

import hashlib
import json
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

import pytest

from app.briefing.compose import briefing_note_path
from app.briefing.config import BRIEFING_TIMEZONE
from app.journaling.review import journal_draft_relative_path
from app.settings.ingestion import SettingsIngestionState
from app.vault.markdown_settings import MarkdownSettingsStore
from app.instance._storage_boundary import RegistryError
from app.instance.instance_state import InstanceStateLayout
from app.instance.runtime import InstanceRegistryRuntime
from app.instance.settings_rebind import (
    SettingsRebindRecord,
    _install_dormant_settings_rebind,
    compatibility_ingress_window,
)
from app.instance.vault_registry import VaultRegistration
from app.instance.vault_registry import KnownVaultRef
from app.api.routes.ingest_binding import ingest_binding_status
from app.vault.manager import VaultContext
from app.vault.paths import resolve_vault_inbox_dir_rel
from app.watcher import registry
from app.watcher import settings_rebind as registry_settings_rebind
from app.watcher.settings_rebind import (
    DormantSettingsRebindReconciler,
    RebindScanReceipt,
    _write_receipt,
    SettingsRebindWatcherReceipt,
    load_settings_rebind_watcher_receipt,
    settings_rebind_watcher_receipt_path,
)
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY
from tests.helpers.vault_settings import initialize_test_vault
from scripts.yaml_roundtrip import dump_frontmatter

pytestmark = pytest.mark.not_pg


def _scheduled_feature_operations() -> registry.ScheduledFeatureOperations:
    """Compose the same feature providers as the watcher CLI."""
    from app.cli import watcher as watcher_cli

    return registry.ScheduledFeatureOperations(
        briefing_tick=watcher_cli.scheduled_briefing_tick,
        youtube_sync_tick=watcher_cli.run_scheduled_sync_tick,
        journal_review_tick=watcher_cli.process_journal_reviews_tick,
    )


def _successful_reload(**kwargs: object) -> SettingsIngestionState:
    del kwargs
    return SettingsIngestionState(state="ok", source="vault")


def _record_reload(reloads: list[Path]):
    def callback(**kwargs: object) -> SettingsIngestionState:
        reloads.append(Path(kwargs["vault_root"]))
        return _successful_reload()

    return callback


def _runtime(root: Path) -> InstanceRegistryRuntime:
    return InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(root / "instance-state", "test"),
        root / "ownership",
    )


def _register(
    runtime: InstanceRegistryRuntime,
    *,
    binding_id: str,
    vault_root: Path,
) -> None:
    runtime.registry.register(
        VaultRegistration(
            vault_binding_id=binding_id,
            ref=f"path:{vault_root}",
            path=str(vault_root),
        ),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )


def _prepare(
    runtime: InstanceRegistryRuntime,
    *,
    desired_revision: int = 1,
    applied_revision: int = 0,
    prior_binding_id: str | None = "binding-a",
    candidate_binding_id: str | None = "binding-b",
) -> SettingsRebindRecord:
    prepared = SettingsRebindRecord(
        desired_revision=desired_revision,
        applied_revision=applied_revision,
        phase="prepared",
        lifecycle_posture="watcher",
        prior_binding_id=prior_binding_id,
        candidate_binding_id=candidate_binding_id,
    )
    runtime.registry.set_settings_rebind_state(
        prepared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    return prepared


def _commit(
    runtime: InstanceRegistryRuntime,
    *,
    desired_revision: int = 1,
    prior_binding_id: str | None = "binding-a",
    candidate_binding_id: str | None = "binding-b",
) -> SettingsRebindRecord:
    committed = SettingsRebindRecord(
        desired_revision=desired_revision,
        applied_revision=desired_revision,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=prior_binding_id,
        candidate_binding_id=candidate_binding_id,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    return committed


def _write_registry_config(path: Path) -> None:
    path.write_text(
        "watchers:\n"
        "  - name: ingest\n"
        "    scope_glob: '*.md,**/*.md'\n"
        "    debounce_ms: 0\n"
        "    rate_limit_per_min: 1000\n"
        "    backoff_seconds: 0\n"
        "    emit_event: ingest.vault.changed\n",
        encoding="utf-8",
    )


def _configure_watcher(
    monkeypatch: pytest.MonkeyPatch,
    *,
    root: Path,
    runtime: InstanceRegistryRuntime,
    vault_a: Path,
    enabled: bool = True,
) -> Path:
    config_path = root / "watchers.yaml"
    _write_registry_config(config_path)
    env = {
        "PKM_ENVIRONMENT": "test",
        "PKM_SETTINGS_PROFILE": "lab",
        "STORE_BACKEND": "memory",
        "WATCHER_ENABLE": "1" if enabled else "0",
        "WATCHER_VAULT_PATH": str(vault_a),
        "WATCHER_DEBOUNCE_MS": "0",
        "WATCHER_RATE_LIMIT_PER_MIN": "1000",
        "WATCHER_STATE_DIR": str(root / "watcher-state"),
        "WATCHER_HEARTBEAT_PATH": str(root / "watcher-heartbeat.json"),
        "WATCHER_STOP_FILE": str(root / "watcher.stop"),
        "WATCHER_TICK_LOG_PATH": str(root / "watcher-ticks.jsonl"),
        "WATCHER_RUN_LOG_PATH": str(root / "watcher-runs.jsonl"),
        "WATCHER_TICK_SLEEP_SECONDS": "0",
        "WATCHER_SUMMARY_INTERVAL": "0",
        "INDEX_OUTBOX_PATH": str(root / "index-outbox.jsonl"),
        "INSTANCE_VAULT_REGISTRY_PATH": str(runtime.registry.path),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return config_path


def _seed_daily_briefing_sentinel(vault_root: Path) -> None:
    """Keep the unrelated scheduled briefing hook out of this watcher fixture."""
    context = VaultContext(status="selected", active_vault_path=str(vault_root))
    briefing = briefing_note_path(
        vault_context=context,
        for_date=datetime.now(ZoneInfo(BRIEFING_TIMEZONE)).date(),
    )
    briefing.parent.mkdir(parents=True, exist_ok=True)
    briefing.write_text("test fixture sentinel\n", encoding="utf-8")


def _fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    prepare: bool = True,
) -> tuple[InstanceRegistryRuntime, Path, Path, Path]:
    vault_a = tmp_path / "vault-a"
    vault_b = tmp_path / "vault-b"
    initialize_test_vault(vault_a)
    initialize_test_vault(vault_b)
    _seed_daily_briefing_sentinel(vault_a)
    _seed_daily_briefing_sentinel(vault_b)
    runtime = _runtime(tmp_path)
    _register(runtime, binding_id="binding-a", vault_root=vault_a)
    _register(runtime, binding_id="binding-b", vault_root=vault_b)
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id="binding-a",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    config_path = _configure_watcher(
        monkeypatch,
        root=tmp_path,
        runtime=runtime,
        vault_a=vault_a,
        enabled=enabled,
    )
    # Capture the ordinary A watcher state before an external producer prepares
    # the dormant revision. The reconciliation tick must finish from this
    # already-running production cursor rather than treating startup as a
    # candidate-root activation.
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    outbox_path = tmp_path / "index-outbox.jsonl"
    if outbox_path.exists():
        outbox_path.unlink()
    if prepare:
        _prepare(runtime)
    return runtime, vault_a, vault_b, config_path


def _outbox_payloads(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _event_paths(root: Path) -> list[str]:
    return [
        str((item.get("payload") or {}).get("vault_path") or "")
        for item in _outbox_payloads(root / "index-outbox.jsonl")
    ]


def test_read_only_registry_config_uses_existing_shared_fence_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False,
    )
    from app.instance import settings_rebind
    from app.instance.vault_registry import VaultRegistryStore

    ingress = runtime.registry.path.parent / "settings-rebind-ingress.lock"
    assert ingress.exists()
    original_open = settings_rebind.os.open
    opens: list[int] = []

    def guarded_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path) == ingress:
            opens.append(flags)
            assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(settings_rebind.os, "open", guarded_open)
    monkeypatch.setattr(
        VaultRegistryStore,
        "load",
        lambda _self: pytest.fail("read-only config used mutating registry load"),
    )
    cfg = registry.load_registry_config(config_path, read_only=True)
    assert cfg.enable is True
    assert opens


@pytest.mark.parametrize("failure", ["missing-lock", "symlink-lock", "pending-transaction"])
def test_read_only_registry_config_refuses_unqualified_existing_state_without_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    runtime, _vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False,
    )
    ingress = runtime.registry.path.parent / "settings-rebind-ingress.lock"
    if failure == "missing-lock":
        ingress.unlink()
    elif failure == "symlink-lock":
        ingress.unlink()
        ingress.symlink_to(runtime.registry.path)
    else:
        runtime.registry.transaction_path.write_text("pending", encoding="utf-8")
    before = {
        path.name: path.read_bytes()
        for path in runtime.registry.path.parent.iterdir()
        if path.is_file() and not path.is_symlink()
    }
    with pytest.raises((OSError, RegistryError)):
        registry.load_registry_config(config_path, read_only=True)
    after = {
        path.name: path.read_bytes()
        for path in runtime.registry.path.parent.iterdir()
        if path.is_file() and not path.is_symlink()
    }
    assert after == before


def test_registry_writers_provision_read_only_ingress_prerequisites(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    ingress = runtime.registry.path.parent / "settings-rebind-ingress.lock"
    assert not ingress.exists()
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id=None,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    assert ingress.exists()
    info = ingress.stat()
    assert info.st_mode & 0o777 == 0o600


def test_read_only_transition_is_refused_inside_held_window(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    with compatibility_ingress_window(runtime.registry, transition=True):
        with pytest.raises(RegistryError, match="cannot transition"):
            with compatibility_ingress_window(
                runtime.registry, transition=True, read_only=True,
            ):
                pytest.fail("invalid read-only transition entered")


def test_read_only_registry_config_blocks_behind_transition_without_writing(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id=None,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    with compatibility_ingress_window(runtime.registry):
        pass
    transition_entered = threading.Event()
    release_transition = threading.Event()
    reader_entered = threading.Event()

    def transition() -> None:
        with compatibility_ingress_window(runtime.registry, transition=True):
            transition_entered.set()
            assert release_transition.wait(timeout=5)

    def reader() -> None:
        with compatibility_ingress_window(runtime.registry, read_only=True):
            reader_entered.set()

    writer = threading.Thread(target=transition)
    observer = threading.Thread(target=reader)
    writer.start()
    assert transition_entered.wait(timeout=5)
    observer.start()
    assert not reader_entered.wait(timeout=0.1)
    release_transition.set()
    writer.join(timeout=5)
    observer.join(timeout=5)
    assert reader_entered.is_set()


def _vault_file_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _revision_receipt_path(root: Path, revision: int) -> Path:
    return settings_rebind_watcher_receipt_path(root / "watcher-state", revision)


def test_production_watcher_reconciler_quiesces_old_binding_without_picker_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, vault_b, config_path = _fixture(tmp_path, monkeypatch)
    old_note = vault_a / "old-root.md"
    old_note.write_text("old-root observation\n", encoding="utf-8")
    candidate_note = vault_b / "candidate-root.md"
    candidate_note.write_text("candidate must stay unseen\n", encoding="utf-8")

    process_env = os.environ.copy()
    repo_root = Path(__file__).resolve().parents[2]
    existing_pythonpath = process_env.get("PYTHONPATH")
    process_env["PYTHONPATH"] = os.pathsep.join(
        part
        for part in (str(repo_root), existing_pythonpath)
        if part
    )
    process_env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli",
            "watcher",
            "run",
            "--config",
            str(config_path),
            "--max-ticks",
            "1",
        ],
        cwd=repo_root,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert process.returncode == 0, process.stdout + process.stderr

    receipt = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert receipt.stage == "acknowledged"
    assert receipt.desired_revision == 1
    assert receipt.prior_binding_id == "binding-a"
    assert receipt.candidate_binding_id == "binding-b"
    assert receipt.acknowledgement is not None
    assert receipt.acknowledgement.scan_kind == "pre_commit"
    assert any(item.relative_path == "old-root.md" for item in receipt.buffer)
    assert runtime.open_settings_rebind_store().read().phase == "prepared"

    event_paths = _event_paths(tmp_path)
    assert str(old_note) in event_paths
    assert str(candidate_note) not in event_paths
    assert all(path.startswith(str(vault_a)) for path in event_paths)


@pytest.mark.parametrize("fault_stage", ["acknowledge", "commit", "drain", "resume"])
def test_dormant_reconciler_failure_matrix_preserves_old_root_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_stage: str,
) -> None:
    runtime, vault_a, vault_b, config_path = _fixture(tmp_path, monkeypatch)
    before = vault_a / "before-ack.md"
    between = vault_a / "between-ack-and-commit.md"
    candidate = vault_b / "candidate.md"
    before.write_text("before\n", encoding="utf-8")
    candidate.write_text("candidate\n", encoding="utf-8")

    tripped = False

    def fail_once(stage: str) -> None:
        nonlocal tripped
        if stage == fault_stage and not tripped:
            tripped = True
            raise RuntimeError(f"injected {stage} fault")

    monkeypatch.setattr("app.watcher.settings_rebind._rebind_fault_point", fail_once)

    if fault_stage == "acknowledge":
        with pytest.raises(RuntimeError, match="injected acknowledge fault"):
            registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    acknowledged = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert acknowledged.stage == "acknowledged"

    between.write_text("between\n", encoding="utf-8")
    _commit(runtime)
    if fault_stage != "acknowledge":
        with pytest.raises(RuntimeError, match=f"injected {fault_stage} fault"):
            registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())

    resumed = vault_a / "after-drain-before-resume.md"
    if fault_stage == "resume":
        resumed.write_text("resume scan\n", encoding="utf-8")

    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    completed = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert completed.stage == "completed"
    assert completed.drain_receipt is not None
    assert completed.drain_receipt.scan_kind == "post_commit"
    buffered = {item.relative_path for item in completed.buffer}
    assert {"before-ack.md", "between-ack-and-commit.md"}.issubset(buffered)
    if fault_stage == "resume":
        assert resumed.name in buffered

    event_paths = _event_paths(tmp_path)
    assert str(before) in event_paths
    assert str(between) in event_paths
    assert candidate.name not in buffered
    if fault_stage == "resume":
        assert str(candidate) in event_paths
    else:
        assert all(path.startswith(str(vault_a)) for path in event_paths)


@pytest.mark.parametrize("scan_blocker", ["kill_switch", "missing_scope"])
def test_prepare_ack_requires_complete_successful_old_root_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scan_blocker: str,
) -> None:
    runtime, _vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    if scan_blocker == "kill_switch":
        (tmp_path / "watcher.stop").touch()
    else:
        monkeypatch.setenv("WATCHER_SCOPE_GLOB", "missing-scope/**/*.md")

    with pytest.raises(RegistryError, match="settings rebind watcher scan"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.open_settings_rebind_store().read().phase == "prepared"
    assert not _revision_receipt_path(tmp_path, 1).exists()


@pytest.mark.parametrize("failure_kind", ["stat", "hash"])
def test_prepare_ack_refuses_incomplete_registry_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    runtime, vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    unreadable = vault_a / "unreadable.md"
    unreadable.write_text("must not be skipped\n", encoding="utf-8")
    healthy = vault_a / "healthy.md"
    healthy.write_text("healthy scope witness\n", encoding="utf-8")

    monkeypatch.setattr(
        registry,
        "iter_vault_markdown_files",
        lambda *_args, **_kwargs: iter((unreadable, healthy)),
    )
    if failure_kind == "stat":
        original_stat = Path.stat

        def fail_selected_stat(path: Path, *args: object, **kwargs: object) -> os.stat_result:
            if path == unreadable:
                raise OSError("injected stat failure")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", fail_selected_stat)
    else:
        original_hash = registry._hash_file

        def fail_selected_hash(path: Path) -> tuple[str, int] | None:
            if path == unreadable:
                return None
            return original_hash(path)

        monkeypatch.setattr(registry, "_hash_file", fail_selected_hash)

    with pytest.raises(RegistryError, match="scan was incomplete"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.open_settings_rebind_store().read().phase == "prepared"
    assert not _revision_receipt_path(tmp_path, 1).exists()


def test_drained_rebind_requires_resumed_old_root_scan_before_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    for index in range(8):
        (vault_a / f"pre-budget-{index}.md").write_text(
            f"pre-budget {index}\n", encoding="utf-8"
        )

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    with pytest.raises(RegistryError, match="settings rebind watcher scan was incomplete"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.open_settings_rebind_store().read().phase == "prepared"
    assert not _revision_receipt_path(tmp_path, 1).exists()

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "500")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    acknowledged = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert acknowledged.stage == "acknowledged"

    _commit(runtime)
    for index in range(8):
        (vault_a / f"post-budget-{index}.md").write_text(
            f"post-budget {index}\n", encoding="utf-8"
        )

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    with pytest.raises(RegistryError, match="settings rebind watcher scan was incomplete"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.open_settings_rebind_store().read().phase == "committed"
    still_acknowledged = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert still_acknowledged.stage == "acknowledged"

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "500")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    drained = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    assert drained.stage == "drained"

    resumed = vault_a / "arrived-after-drain.md"
    resumed.write_text("resumed old-root work\n", encoding="utf-8")
    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    with pytest.raises(RegistryError, match="settings rebind watcher scan was incomplete"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    assert load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1)).stage == "drained"

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "500")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    completed = load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1))
    assert completed.stage == "completed"
    assert resumed.name in {item.relative_path for item in completed.buffer}
    assert str(resumed) in _event_paths(tmp_path)
    assert all(path.startswith(str(vault_a)) for path in _event_paths(tmp_path))


def test_partial_scan_cannot_acknowledge_prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incomplete old-root scan must not produce a prepare acknowledgement."""
    runtime, vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    for index in range(8):
        (vault_a / f"partial-{index}.md").write_text("partial\n", encoding="utf-8")

    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    with pytest.raises(RegistryError, match="settings rebind watcher scan was incomplete"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.open_settings_rebind_store().read().phase == "prepared"
    assert not _revision_receipt_path(tmp_path, 1).exists()


def test_rebind_receipt_buffer_is_bounded_to_current_revision_observation_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runtime_value, vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    state_path = tmp_path / "watcher-state" / "watcher_state_ingest.json"
    state_payload = json.loads(state_path.read_text(encoding="utf-8"))
    files = state_payload.setdefault("files", {})
    assert isinstance(files, dict)

    historical_count = 64
    for index in range(historical_count):
        relative_path = f"historical-{index}.md"
        historical = vault_a / relative_path
        content = f"historical {index}\n".encode()
        historical.write_bytes(content)
        files[relative_path] = {
            "mtime": historical.stat().st_mtime,
            "hash": hashlib.sha256(content).hexdigest(),
            "trace_id": f"historical-trace-{index}",
        }
    state_path.write_text(json.dumps(state_payload), encoding="utf-8")

    current = vault_a / "current-window.md"
    current.write_text("current revision\n", encoding="utf-8")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    receipt = load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1))
    assert [item.relative_path for item in receipt.buffer] == ["current-window.md"]
    assert len(receipt.buffer) < historical_count


def test_reconciler_uses_revision_bound_receipts_for_monotonic_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _vault_a, vault_b, config_path = _fixture(tmp_path, monkeypatch)

    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    _commit(runtime)
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    _prepare(runtime, desired_revision=2, applied_revision=1)
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    revision_one = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 1)
    )
    revision_two = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, 2)
    )
    assert revision_one.desired_revision == 1
    assert revision_one.stage == "completed"
    assert revision_two.desired_revision == 2
    assert revision_two.stage == "acknowledged"
    assert not any(path.startswith(str(vault_b)) for path in _event_paths(tmp_path))

    _write_receipt(
        _revision_receipt_path(tmp_path, 2),
        SettingsRebindWatcherReceipt(
            desired_revision=revision_two.desired_revision,
            prior_binding_id=revision_two.prior_binding_id,
            candidate_binding_id="binding-c",
            stage=revision_two.stage,
            buffer=revision_two.buffer,
            acknowledgement=revision_two.acknowledgement,
            drain_receipt=revision_two.drain_receipt,
            resume_ready_at=revision_two.resume_ready_at,
        ),
    )
    with pytest.raises(
        RegistryError,
        match="receipt does not match durable authority",
    ):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())


def test_dormant_no_lifecycle_reconciles_without_unsealing_picker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, _vault_b, config_path = _fixture(
        tmp_path,
        monkeypatch,
        enabled=False,
    )

    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    no_lifecycle = runtime.open_settings_rebind_store().read()
    assert no_lifecycle.phase == "no_lifecycle"
    assert no_lifecycle.lifecycle_posture == "no_lifecycle"
    assert no_lifecycle.desired_revision == no_lifecycle.applied_revision == 1

    missing_root = tmp_path / "missing-record"
    missing_runtime = _runtime(missing_root)
    _register(missing_runtime, binding_id="binding-a", vault_root=vault_a)
    missing_config = _configure_watcher(
        monkeypatch,
        root=missing_root,
        runtime=missing_runtime,
        vault_a=vault_a,
        enabled=False,
    )
    with pytest.raises(RegistryError, match="settings rebind record is not installed"):
        registry.run_registry_once(missing_config, ingest_changed_payload=observed_ingest_payload())

    no_vault_root = tmp_path / "no-vault"
    no_vault_runtime = _runtime(no_vault_root)
    _register(no_vault_runtime, binding_id="binding-b", vault_root=_vault_b)
    _install_dormant_settings_rebind(
        no_vault_runtime.registry,
        binding_id=None,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    _prepare(
        no_vault_runtime,
        prior_binding_id=None,
        candidate_binding_id="binding-b",
    )
    no_vault_config = _configure_watcher(
        monkeypatch,
        root=no_vault_root,
        runtime=no_vault_runtime,
        vault_a=vault_a,
        enabled=True,
    )
    monkeypatch.delenv("WATCHER_VAULT_PATH")

    registry.run_registry_once(no_vault_config, ingest_changed_payload=observed_ingest_payload())

    no_vault = no_vault_runtime.open_settings_rebind_store().read()
    assert no_vault.phase == "no_lifecycle"
    assert no_vault.prior_binding_id is None
    assert no_vault.candidate_binding_id == "binding-b"

    picker_sources = "\n".join(
        path.read_text(encoding="utf-8")
        for root in (Path("app/api"), Path("app/vault"))
        for path in root.rglob("*.py")
    )
    assert "settings-rebind-initiate" not in picker_sources
    assert "set_settings_rebind_state(" not in picker_sources


def test_prepare_drains_and_final_scans_old_binding_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, _vault_b, config_path = _fixture(tmp_path, monkeypatch)
    before = vault_a / "before-final-scan.md"
    between = vault_a / "between-final-scans.md"
    before.write_text("before\n", encoding="utf-8")
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    _commit(runtime)
    between.write_text("between\n", encoding="utf-8")

    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())

    receipt = load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1))
    assert receipt.stage == "completed"
    assert {item.relative_path for item in receipt.buffer} >= {
        "before-final-scan.md",
        "between-final-scans.md",
    }


def test_direct_filesystem_write_between_scan_and_commit_is_receipted_under_old_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, vault_b, config_path = _fixture(tmp_path, monkeypatch)
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    between = vault_a / "direct-between-scan-and-commit.md"
    between.write_text("old root remains authoritative\n", encoding="utf-8")
    _commit(runtime)
    candidate = vault_b / "must-not-be-seen.md"
    candidate.write_text("candidate\n", encoding="utf-8")

    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())

    receipt = load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1))
    assert receipt.stage == "completed"
    assert any(item.relative_path == between.name for item in receipt.buffer)
    assert candidate.name not in {item.relative_path for item in receipt.buffer}
    assert all(path.startswith(str(vault_a)) for path in _event_paths(tmp_path))


@pytest.mark.parametrize("fault_stage", ["prepare", "commit", "reload", "reload_complete"])
def test_prepare_commit_resume_is_failure_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_stage: str,
) -> None:
    from app.instance.settings_rebind import SettingsRebindActivation

    vault_a = tmp_path / "vault-a"
    vault_b = tmp_path / "vault-b"
    initialize_test_vault(vault_a)
    initialize_test_vault(vault_b)
    runtime = _runtime(tmp_path)
    _register(runtime, binding_id="binding-a", vault_root=vault_a)
    _register(runtime, binding_id="binding-b", vault_root=vault_b)
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id="binding-a",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    monkeypatch.setenv("WATCHER_ENABLE", "0")
    tripped = False
    reloads: list[Path] = []
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _record_reload(reloads),
    )

    def fail_once(stage: str) -> None:
        nonlocal tripped
        if stage == fault_stage and not tripped:
            tripped = True
            raise RuntimeError(f"injected {stage} fault")

    monkeypatch.setattr("app.instance.settings_rebind._activation_fault_point", fail_once)
    registration = runtime.registry.load().registrations["binding-b"]
    selection = KnownVaultRef(
        ref=registration.ref,
        path=registration.path,
        vault_id=registration.vault_id,
        vault_name=registration.vault_name,
        local_instance_id=registration.local_instance_id,
        last_opened_at="2026-08-30T00:00:00Z",
    )
    activation = SettingsRebindActivation.from_environment(runtime.registry)
    with pytest.raises(RuntimeError, match=f"injected {fault_stage} fault"):
        activation.activate(
            selection=selection,
            candidate_binding_id="binding-b",
            candidate_root=vault_b,
        )

    record = runtime.open_settings_rebind_store().read()
    if fault_stage == "prepare":
        assert record.candidate_binding_id == "binding-a"
        assert runtime.registry.load().last_active_vault_ref is None
        assert record.phase == "dormant"
    else:
        assert record.candidate_binding_id == "binding-b"
        assert runtime.registry.load().last_active_vault_ref == registration.ref
        assert record.phase == "no_lifecycle"
        if fault_stage == "reload_complete":
            assert record.reload_revision == 1
            assert reloads == [vault_b]
        else:
            assert record.reload_revision == 0
            activation.activate(
                selection=selection,
                candidate_binding_id="binding-b",
                candidate_root=vault_b,
            )
            assert reloads == [vault_b]
            assert runtime.open_settings_rebind_store().read().reload_revision == 1
        activation.activate(
            selection=selection,
            candidate_binding_id="binding-b",
            candidate_root=vault_b,
        )
        assert reloads == [vault_b]


def test_reload_callback_success_before_marker_allows_one_idempotent_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marker-write crash replays once, then durable completion suppresses retries."""
    from app.instance.settings_rebind import SettingsRebindActivation

    vault_a = tmp_path / "vault-a"
    vault_b = tmp_path / "vault-b"
    initialize_test_vault(vault_a)
    initialize_test_vault(vault_b)
    runtime = _runtime(tmp_path)
    _register(runtime, binding_id="binding-a", vault_root=vault_a)
    _register(runtime, binding_id="binding-b", vault_root=vault_b)
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id="binding-a",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    monkeypatch.setenv("WATCHER_ENABLE", "0")
    reloads: list[Path] = []
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _record_reload(reloads),
    )
    registration = runtime.registry.load().registrations["binding-b"]
    selection = KnownVaultRef(
        ref=registration.ref,
        path=registration.path,
        vault_id=registration.vault_id,
        vault_name=registration.vault_name,
        local_instance_id=registration.local_instance_id,
        last_opened_at="2026-08-30T00:00:00Z",
    )
    activation = SettingsRebindActivation.from_environment(runtime.registry)
    original_write_locked = runtime.registry._write_locked
    tripped = False

    def fail_marker_write(snapshot: object) -> None:
        nonlocal tripped
        payload = getattr(snapshot, "settings_rebind", None)
        if isinstance(payload, dict) and payload.get("reloadRevision") == 1 and not tripped:
            tripped = True
            raise RuntimeError("simulated marker write crash")
        original_write_locked(snapshot)

    monkeypatch.setattr(runtime.registry, "_write_locked", fail_marker_write)
    with pytest.raises(RuntimeError, match="simulated marker write crash"):
        activation.activate(
            selection=selection,
            candidate_binding_id="binding-b",
            candidate_root=vault_b,
        )
    assert reloads == [vault_b]
    assert runtime.open_settings_rebind_store().read().reload_revision == 0

    monkeypatch.setattr(runtime.registry, "_write_locked", original_write_locked)
    activation.activate(
        selection=selection,
        candidate_binding_id="binding-b",
        candidate_root=vault_b,
    )
    assert reloads == [vault_b, vault_b]
    assert runtime.open_settings_rebind_store().read().reload_revision == 1

    activation.activate(
        selection=selection,
        candidate_binding_id="binding-b",
        candidate_root=vault_b,
    )
    assert reloads == [vault_b, vault_b]


def test_committed_revision_survives_event_loss_and_process_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, vault_a, vault_b, config_path = _fixture(tmp_path, monkeypatch)
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    _commit(runtime)
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())

    restarted = _runtime(tmp_path)
    assert restarted.open_settings_rebind_store().read().phase == "committed"
    assert load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1)).stage == "completed"

    after_restart = vault_b / "after-restart.md"
    after_restart.write_text("candidate remains authoritative after restart\n", encoding="utf-8")
    process_env = os.environ.copy()
    repo_root = Path(__file__).resolve().parents[2]
    existing_pythonpath = process_env.get("PYTHONPATH")
    process_env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(repo_root), existing_pythonpath) if part
    )
    process_env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli",
            "watcher",
            "run",
            "--config",
            str(config_path),
            "--max-ticks",
            "1",
        ],
        cwd=repo_root,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert str(after_restart) in _event_paths(tmp_path)
    assert all(path == "" or path.startswith(str(vault_b)) for path in _event_paths(tmp_path))
    assert str(vault_a) not in _event_paths(tmp_path)


def test_disabled_watcher_is_durable_no_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, enabled=False
    )
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    record = runtime.open_settings_rebind_store().read()
    assert record.phase == "no_lifecycle"
    assert record.desired_revision == record.applied_revision == 1


def test_enabled_idle_watcher_adopts_first_durable_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WATCHER_ENABLE=1 without a path idles, then adopts the first selection."""
    from app.vault.manager import VaultManager

    runtime, _vault_a, vault_b, config_path = _fixture(
        tmp_path, monkeypatch, enabled=False
    )
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.delenv("WATCHER_VAULT_PATH")
    VaultManager().select_vault(vault_b)

    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    heartbeat = json.loads(
        (tmp_path / "watcher-heartbeat.json").read_text(encoding="utf-8")
    )
    assert heartbeat["vault_path"] == str(vault_b)
    assert runtime.open_settings_rebind_store().read().phase == "no_lifecycle"


def test_idle_enabled_watcher_rejects_disabled_first_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The idle-enabled API path validates watcher policy before no_lifecycle commit."""
    from app.vault.manager import VaultManager

    runtime, _vault_a, vault_b, _config_path = _fixture(
        tmp_path, monkeypatch, enabled=False
    )
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.delenv("WATCHER_VAULT_PATH")
    local_path = vault_b / "settings" / "local.md"
    settings_store = MarkdownSettingsStore()
    local_doc = settings_store.read(local_path)
    frontmatter = dict(local_doc.frontmatter)
    frontmatter["enableVaultWatcher"] = False
    settings_store.write_frontmatter(local_path, frontmatter, body=local_doc.body)

    with pytest.raises(RegistryError, match="disabled by local settings"):
        VaultManager().select_vault(vault_b)

    assert runtime.open_settings_rebind_store().read().phase == "prepared"


def test_candidate_watcher_permission_is_revalidated_at_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registered candidate with watcher disabled cannot become a scan root."""
    runtime, _vault_a, vault_b, _config_path = _fixture(
        tmp_path, monkeypatch, enabled=False, prepare=False
    )
    local_path = vault_b / "settings" / "local.md"
    settings_store = MarkdownSettingsStore()
    local_doc = settings_store.read(local_path)
    frontmatter = dict(local_doc.frontmatter)
    frontmatter["enableVaultWatcher"] = False
    settings_store.write_frontmatter(local_path, frontmatter, body=local_doc.body)
    record = _commit(runtime)
    reconciler = DormantSettingsRebindReconciler(
        registry_path=runtime.registry.path,
        state_dir=tmp_path / "watcher-state",
    )

    with pytest.raises(RegistryError, match="disabled by local settings"):
        reconciler.candidate_vault_path(record)


def test_disabled_candidate_cannot_complete_api_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Candidate policy failure leaves the API transition prepared, not complete."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, vault_b, config_path = _fixture(
        tmp_path, monkeypatch, enabled=True, prepare=False
    )
    local_path = vault_b / "settings" / "local.md"
    settings_store = MarkdownSettingsStore()
    local_doc = settings_store.read(local_path)
    frontmatter = dict(local_doc.frontmatter)
    frontmatter["enableVaultWatcher"] = False
    settings_store.write_frontmatter(local_path, frontmatter, body=local_doc.body)
    registration = runtime.registry.load().registrations["binding-b"]
    selection = KnownVaultRef(
        ref=registration.ref,
        path=registration.path,
        vault_id=registration.vault_id,
        vault_name=registration.vault_name,
        local_instance_id=registration.local_instance_id,
        last_opened_at="2026-08-30T00:00:00Z",
    )

    def run_watcher_for_ack(
        _activation: SettingsRebindActivation,
        _record: SettingsRebindRecord,
        *,
        required_stage: str,
    ) -> None:
        assert required_stage == "acknowledged"
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    monkeypatch.setattr(SettingsRebindActivation, "_wait_for_stage", run_watcher_for_ack)
    with pytest.raises(RegistryError, match="disabled by local settings"):
        SettingsRebindActivation(
            runtime.registry,
            watcher_state_dir=tmp_path / "watcher-state",
            watcher_enabled=True,
        ).activate(
            selection=selection,
            candidate_binding_id="binding-b",
            candidate_root=vault_b,
        )

    assert runtime.open_settings_rebind_store().read().phase == "prepared"
    assert not (tmp_path / "watcher-state" / "settings-rebind-watcher-r1.json").exists()


def test_same_target_prepared_selection_finishes_durable_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A picker racing an existing prepared target must not bypass activation."""
    from app.vault.manager import VaultManager

    runtime, _vault_a, vault_b, _config_path = _fixture(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHER_ENABLE", "0")
    reloads: list[Path] = []
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _record_reload(reloads),
    )

    selected = VaultManager().select_vault(vault_b)

    record = runtime.open_settings_rebind_store().read()
    assert selected.active_vault_path == str(vault_b)
    assert record.phase == "no_lifecycle"
    assert record.candidate_binding_id == "binding-b"
    assert record.desired_revision == record.applied_revision == 1


def test_concurrent_same_target_callers_wait_for_commit_and_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both same-target callers remain blocked until the protected transition resumes."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, vault_b, _config_path = _fixture(
        tmp_path,
        monkeypatch,
        prepare=False,
    )
    reloads: list[Path] = []
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _record_reload(reloads),
    )
    registration = runtime.registry.load().registrations["binding-b"]
    selection = KnownVaultRef(
        ref=registration.ref,
        path=registration.path,
        vault_id=registration.vault_id,
        vault_name=registration.vault_name,
        local_instance_id=registration.local_instance_id,
        last_opened_at="2026-08-30T00:00:00Z",
    )
    acknowledge_barrier = threading.Barrier(2)
    resume_event = threading.Event()
    results: list[SettingsRebindRecord] = []
    errors: list[BaseException] = []

    def wait_for_stage(
        _activation: SettingsRebindActivation,
        _record: SettingsRebindRecord,
        *,
        required_stage: str,
    ) -> None:
        if required_stage == "acknowledged":
            acknowledge_barrier.wait(timeout=5)
        else:
            assert resume_event.wait(timeout=5)

    monkeypatch.setattr(SettingsRebindActivation, "_wait_for_stage", wait_for_stage)

    def run_activation() -> None:
        try:
            result = SettingsRebindActivation(
                runtime.registry,
                watcher_state_dir=tmp_path / "watcher-state",
                watcher_enabled=True,
            ).activate(
                selection=selection,
                candidate_binding_id="binding-b",
                candidate_root=vault_b,
            )
            results.append(result)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run_activation) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if runtime.open_settings_rebind_store().read().phase == "committed":
                break
            time.sleep(0.01)
        assert runtime.open_settings_rebind_store().read().phase == "committed"
        assert results == []
    finally:
        resume_event.set()
        for thread in threads:
            thread.join(timeout=5)

    assert not errors
    assert len(results) == 2
    assert {result.phase for result in results} == {"committed"}
    assert reloads == [vault_b]


def test_completed_rebind_wait_allows_both_post_commit_scan_cycles(
    tmp_path: Path,
) -> None:
    """Completion waits for drain plus the resumed old-root scan."""
    from app.instance.settings_rebind import SettingsRebindActivation

    activation = SettingsRebindActivation(
        _runtime(tmp_path).registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=5.0,
    )

    assert activation._wait_timeout_seconds == 5.0
    assert activation._stage_wait_timeout("acknowledged") == 5.0
    assert activation._stage_wait_timeout("completed") == 10.0


def test_settings05_parent_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production API seam and the separate watcher converge end-to-end."""
    from app.vault.manager import VaultManager

    runtime, _vault_a, vault_b, config_path = _fixture(
        tmp_path,
        monkeypatch,
        prepare=False,
    )
    # This acceptance test exercises the production picker as the prepare
    # producer, so begin from the durable A binding rather than the prepared
    # B revision used by the watcher-only scenarios above.
    monkeypatch.setenv(
        "WATCHER_STATE_DIR",
        str(tmp_path / "acceptance-watcher-state"),
    )
    monkeypatch.setenv("SETTINGS_REBIND_WAIT_TIMEOUT_SECONDS", "15")
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.05")
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _successful_reload,
    )
    process_env = os.environ.copy()
    repo_root = Path(__file__).resolve().parents[2]
    existing_pythonpath = process_env.get("PYTHONPATH")
    process_env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(repo_root), existing_pythonpath) if part
    )
    process_env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app.cli",
            "watcher",
            "run",
            "--config",
            str(config_path),
            "--max-ticks",
            "600",
        ],
        cwd=repo_root,
        env=process_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout = stderr = ""
    try:
        selected = VaultManager().select_vault(vault_b)
        assert selected.active_vault_path == str(vault_b)
        post_commit = vault_b / "post-commit.md"
        post_commit.write_text("visible after the durable commit\n", encoding="utf-8")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            record = runtime.open_settings_rebind_store().read()
            if record.phase == "committed" and str(post_commit) in _event_paths(tmp_path):
                break
            time.sleep(0.05)
        if process.poll() is None:
            process.terminate()
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
    # The long-lived child is intentionally terminated after the durable
    # commit/event observation; a naturally exhausted max-ticks run is also
    # accepted.
    assert process.returncode in {0, -15}, stdout + stderr
    record = runtime.open_settings_rebind_store().read()
    assert record.phase == "committed"
    assert record.desired_revision == record.applied_revision == 1
    assert str(post_commit) in _event_paths(tmp_path)
    status = ingest_binding_status(
        selected_vault_path=str(vault_b),
        heartbeat_path=tmp_path / "watcher-heartbeat.json",
    )
    assert status.rebind_phase == "committed"
    assert status.rebind_desired_revision == status.rebind_applied_revision == 1


def _first_selection_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[InstanceRegistryRuntime, Path, Path, Path]:
    """Env-root watcher on A over a registry that has never bound a vault."""
    vault_a = tmp_path / "vault-a"
    vault_b = tmp_path / "vault-b"
    initialize_test_vault(vault_a)
    initialize_test_vault(vault_b)
    _seed_daily_briefing_sentinel(vault_a)
    _seed_daily_briefing_sentinel(vault_b)
    runtime = _runtime(tmp_path)
    _register(runtime, binding_id="binding-a", vault_root=vault_a)
    _register(runtime, binding_id="binding-b", vault_root=vault_b)
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id=None,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    config_path = _configure_watcher(
        monkeypatch,
        root=tmp_path,
        runtime=runtime,
        vault_a=vault_a,
        enabled=True,
    )
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    outbox_path = tmp_path / "index-outbox.jsonl"
    if outbox_path.exists():
        outbox_path.unlink()
    monkeypatch.setattr(
        "app.settings.ingestion.ingest_settings",
        _successful_reload,
    )
    return runtime, vault_a, vault_b, config_path


def _selection_for(runtime: InstanceRegistryRuntime, binding_id: str) -> KnownVaultRef:
    registration = runtime.registry.load().registrations[binding_id]
    return KnownVaultRef(
        ref=registration.ref,
        path=registration.path,
        vault_id=registration.vault_id,
        vault_name=registration.vault_name,
        local_instance_id=registration.local_instance_id,
        last_opened_at="2026-09-23T00:00:00Z",
    )


def _run_watcher_while_waiting(
    monkeypatch: pytest.MonkeyPatch,
    config_path: Path,
) -> None:
    """Drive the separately running watcher from inside the API stage wait."""
    from app.instance.settings_rebind import SettingsRebindActivation

    original_wait = SettingsRebindActivation._wait_for_stage

    def wait_for_stage(
        activation: SettingsRebindActivation,
        record: SettingsRebindRecord,
        *,
        required_stage: str,
    ) -> None:
        for _ in range(3):
            registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
        original_wait(activation, record, required_stage=required_stage)

    monkeypatch.setattr(SettingsRebindActivation, "_wait_for_stage", wait_for_stage)


def test_enabled_static_root_watcher_adopts_first_selection_of_its_own_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644: an env-root watcher brackets the first selection of its own root."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    note = vault_a / "first-adoption.md"
    note.write_text("observed across first adoption\n", encoding="utf-8")
    _run_watcher_while_waiting(monkeypatch, config_path)

    result = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0.5,
    ).activate(
        selection=_selection_for(runtime, "binding-a"),
        candidate_binding_id="binding-a",
        candidate_root=vault_a,
    )

    assert result.phase == "committed"
    assert result.prior_binding_id is None
    assert result.candidate_binding_id == "binding-a"
    assert result.reload_revision == result.desired_revision
    snapshot = runtime.registry.load()
    assert snapshot.last_active_vault_ref == snapshot.registrations["binding-a"].ref
    receipt = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, result.desired_revision)
    )
    assert receipt.stage == "completed"
    assert receipt.prior_binding_id is None
    assert receipt.candidate_binding_id == "binding-a"

    # The watcher keeps scanning its root after the handoff.
    later = vault_a / "after-adoption.md"
    later.write_text("still watched\n", encoding="utf-8")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    event_paths = _event_paths(tmp_path)
    assert str(later) in event_paths
    assert all(path.startswith(str(vault_a)) for path in event_paths if path)


def test_committed_first_adoption_without_receipt_recovers_from_fresh_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A committed first adoption with a lost receipt must recover from a real scan."""
    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    source_bytes = runtime.registry.path.read_bytes()
    inbox_note = vault_a / resolve_vault_inbox_dir_rel(vault_a).value / "uuidless-recovery.md"
    inbox_note.parent.mkdir(parents=True, exist_ok=True)
    inbox_note.write_text("# UUID-less recovery source\n", encoding="utf-8")
    inbox_source_bytes = inbox_note.read_bytes()
    (vault_a / "cold-recovery.md").write_text(
        "observed during first-adoption recovery\n", encoding="utf-8"
    )

    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert runtime.registry.path.read_bytes() == source_bytes
    assert inbox_note.read_bytes() == inbox_source_bytes
    receipt = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, committed.desired_revision)
    )
    assert receipt.stage == "completed"
    assert receipt.prior_binding_id is None
    assert receipt.candidate_binding_id == "binding-a"
    assert receipt.evidence_kind == "first_adoption_recovery"
    assert receipt.recovery_scan is not None
    assert receipt.recovery_scan.scan_kind == "recovery"
    # Recovery is observation-only: source bytes and delivery eligibility are
    # preserved until the first stable ordinary cycle.
    assert str(vault_a / "cold-recovery.md") not in _event_paths(tmp_path)
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    assert str(vault_a / "cold-recovery.md") in _event_paths(tmp_path)


@pytest.mark.parametrize("entrypoint", ["once", "forever"])
def test_first_adoption_recovery_once_and_forever_defer_source_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    """Both production entrypoints preserve the source tree until stable work resumes."""
    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    day = date(2026, 10, 19)
    candidate = vault_a / journal_draft_relative_path(vault_a, day, is_addendum=False)
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_text(
        dump_frontmatter(
            {
                "uuid": "journal-cold-recovery",
                "kind": "journal-draft",
                "journal_candidate_type": "primary",
                "for_date": day.isoformat(),
                "derived_by": "conversation",
                "authority_state": "proposal",
                "sources": ["session:6256"],
            },
            "Deferred journal source\n",
        )
        + "\n%% AI:Start %%\n"
        + "## AI-åtgärder\n\n"
        + "- [x] Accept this draft as today's journal entry\n"
        + "- [ ] Dismiss this journal candidate\n"
        + "%% AI:End %%\n",
        encoding="utf-8",
    )
    before = _vault_file_bytes(vault_a)

    if entrypoint == "once":
        registry.run_registry_once(
            config_path, scheduled_feature_operations=_scheduled_feature_operations(),
            ingest_changed_payload=observed_ingest_payload(),
        )
    else:
        registry.run_registry_forever(
            config_path, max_ticks=1, scheduled_feature_operations=_scheduled_feature_operations(),
            ingest_changed_payload=observed_ingest_payload(),
        )

    assert _vault_file_bytes(vault_a) == before
    assert candidate.exists()
    assert not (vault_a / "1_Calendar/Daily/2026-10-19.md").exists()
    assert _event_paths(tmp_path) == []
    assert not (tmp_path / "watcher-state/journal-review-outbox.jsonl").exists()

    registry.run_registry_forever(
        config_path, max_ticks=1, scheduled_feature_operations=_scheduled_feature_operations(),
        ingest_changed_payload=observed_ingest_payload(),
    )

    assert not candidate.exists()
    assert (vault_a / "1_Calendar/Daily/2026-10-19.md").exists()


@pytest.mark.parametrize("entrypoint", ["once", "forever"])
def test_first_adoption_recovery_preserves_settings_identity_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    """A selected root needing ordinary identity healing stays untouched in recovery."""
    from app.vault.manager import VaultManager
    from app.write_guard import DEFAULT_WRITE_GUARD

    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    source = vault_a / "settings/local.md"
    settings_store = MarkdownSettingsStore()
    document = settings_store.read(source)
    frontmatter = dict(document.frontmatter)
    frontmatter.pop("localInstanceId")
    settings_store.write_frontmatter(source, frontmatter, body=document.body)
    assert VaultManager().validate_vault(vault_a, heal_identity=False).status == "selected"
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    source_tree = _vault_file_bytes(vault_a)
    registry_bytes = runtime.registry.path.read_bytes()
    # The separate producer inventory's strict persisted-ID preflight is not
    # relaxed by recovery's nonmutating classification of this selected root.
    with pytest.raises(ValueError, match="requires persisted vault identities"):
        registry.load_registry_config(config_path, read_only=True)
    assert _vault_file_bytes(vault_a) == source_tree

    if entrypoint == "once":
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    else:
        registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())

    assert _vault_file_bytes(vault_a) == source_tree
    assert runtime.registry.path.read_bytes() == registry_bytes
    receipt = load_settings_rebind_watcher_receipt(_revision_receipt_path(tmp_path, 1))
    assert receipt.stage == "completed"
    assert receipt.evidence_kind == "first_adoption_recovery"
    # Recovery changes no machine-role or producer-policy rule: ordinary
    # startup still performs its established, guarded identity-heal transition.
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    assert settings_store.read(source).frontmatter.get("localInstanceId")


@pytest.mark.parametrize("entrypoint", ["once", "forever"])
def test_first_adoption_recovery_preserves_pending_removals_until_ordinary_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    """Recovery presence is not delivery of a retained settings-source removal."""
    from app.receipts.settings_receipts import query_settings_receipts
    from app.vault.manager import VaultManager
    from app.vault.settings_service import SettingsService
    from app.write_guard import DEFAULT_WRITE_GUARD

    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    source_rel = Path("settings/youtube.md")
    source = vault_a / source_rel
    settings_store = MarkdownSettingsStore()
    document = settings_store.read(source)
    settings_store.write_frontmatter(
        source,
        {**document.frontmatter, "youtubeSync.enabled": True},
        body=document.body,
    )
    removed_note_rel = Path("removed-before-recovery.md")
    removed_note = vault_a / removed_note_rel
    removed_note.write_text("previously delivered ordinary content\n", encoding="utf-8")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    context = VaultManager().validate_vault(vault_a)
    service = SettingsService()
    assert service.resolve_accepted_runtime_gating(context)["youtubeSync.enabled"].value is True
    cfg = registry.load_registry_config(config_path)
    state_path = registry._state_path(cfg.state_dir, "ingest")
    before = registry._load_registry_state(state_path)
    retained_entries = {
        str(rel): before.file_entry(str(rel))
        for rel in (source_rel, removed_note_rel)
    }
    assert all(entry and entry.get("hash") for entry in retained_entries.values())

    source.unlink()
    removed_note.unlink()
    source_tree = _vault_file_bytes(vault_a)
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    registry_bytes = runtime.registry.path.read_bytes()
    receipt_path = _revision_receipt_path(tmp_path, 1)
    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    incomplete_ticks = 0
    for _ in range(100):
        try:
            if entrypoint == "once":
                registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
            else:
                registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
        except RegistryError as exc:
            assert "scan was incomplete" in str(exc)
            incomplete_ticks += 1
        # Every call reloads the durable checkpoint and sidecar, including the
        # final complete generation before publishing its recovery receipt.
        recovered_state = registry._load_registry_state(state_path)
        assert {
            rel: recovered_state.file_entry(rel) for rel in retained_entries
        } == retained_entries
        assert _vault_file_bytes(vault_a) == source_tree
        assert runtime.registry.path.read_bytes() == registry_bytes
        assert service.resolve_accepted_runtime_gating(context)["youtubeSync.enabled"].value is True
        if receipt_path.exists():
            break
    else:
        pytest.fail("bounded recovery never completed")
    assert incomplete_ticks > 0
    recovery_receipt = load_settings_rebind_watcher_receipt(receipt_path)
    assert recovery_receipt.evidence_kind == "first_adoption_recovery"
    assert recovery_receipt.stage == "completed"
    receipt_bytes = receipt_path.read_bytes()

    # The next stable entrypoint starts a normal generation, observes the
    # retained absence, and applies its existing governed reset exactly once.
    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "10000")
    ordinary = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())["ingest"]
    assert ordinary["runtime_gating_owner_file_deletions_in_tick"] == 1
    assert service.resolve_accepted_runtime_gating(context)["youtubeSync.enabled"].value is False
    ordinary_state = registry._load_registry_state(state_path)
    assert all(ordinary_state.file_entry(rel) is None for rel in retained_entries)
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    rows = query_settings_receipts(outbox_path=tmp_path / "index-outbox.jsonl").rows
    assert [
        (row.old_value, row.new_value)
        for row in rows
        if row.key == "youtubeSync.enabled"
    ] == [(False, True), (True, None)]
    assert receipt_path.read_bytes() == receipt_bytes


def test_first_adoption_recovery_starts_a_new_scan_generation_after_partial_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery restarts a persisted partial cursor instead of reusing it as proof."""
    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    (vault_a / "aaa-recovery-cursor-prefix.md").write_text(
        "prefix before recovery\n", encoding="utf-8"
    )
    (vault_a / "zzz-recovery-cursor-tail.md").write_text(
        "tail after cursor\n", encoding="utf-8"
    )
    monkeypatch.setenv("WATCHER_MAX_SCANNED_FILES_PER_TICK", "1")
    partial_generation: int | None = None
    for _ in range(30):
        summary = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())["ingest"]
        if summary.get("scan_in_progress") is True:
            partial_generation = int(summary["scan_generation"])
            break
    assert partial_generation is not None

    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    recovered_summary: dict[str, object] | None = None
    for _ in range(100):
        try:
            recovered_summary = registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())["ingest"]
            break
        except RegistryError as exc:
            assert "scan was incomplete" in str(exc)
    assert recovered_summary is not None

    receipt = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, committed.desired_revision)
    )
    assert receipt.stage == "completed"
    assert receipt.evidence_kind == "first_adoption_recovery"
    assert int(recovered_summary["scan_generation"]) > partial_generation


def test_missing_receipt_recovery_refuses_non_first_adoption_or_wrong_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery never widens to prior bindings or a different configured root."""
    runtime, _vault_a, vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    for desired_revision, case in enumerate(("prior-binding", "wrong-root"), start=1):
        committed = SettingsRebindRecord(
            desired_revision=desired_revision,
            applied_revision=desired_revision,
            phase="committed",
            lifecycle_posture="watcher",
            prior_binding_id="binding-a" if case == "prior-binding" else None,
            candidate_binding_id="binding-b",
            reload_revision=desired_revision,
            scalar_drain_revision=desired_revision,
        )
        runtime.registry.set_settings_rebind_state(
            committed.as_payload(),
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        (vault_b / f"{case}.md").write_text("must not be scanned\n", encoding="utf-8")

        with pytest.raises(RegistryError, match="settings rebind|prior binding"):
            registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

        assert not _revision_receipt_path(tmp_path, desired_revision).exists()
        assert not any(path.startswith(str(vault_b)) for path in _event_paths(tmp_path))


def test_missing_receipt_recovery_refuses_incomplete_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A committed first adoption without the reload marker remains refused."""
    runtime, _vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=0,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    with pytest.raises(RegistryError, match="reload completion"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert not _revision_receipt_path(tmp_path, 1).exists()


@pytest.mark.parametrize("scan_blocker", ["kill_switch", "zero_match", "receipt_write"])
def test_first_adoption_recovery_requires_successful_scan_and_is_restart_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scan_blocker: str,
) -> None:
    """Failed or zero-match scans do not acknowledge; retry and repeat converge."""
    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    (vault_a / "recovery-retry.md").write_text("retry me\n", encoding="utf-8")
    if scan_blocker == "kill_switch":
        (tmp_path / "watcher.stop").touch()
        expected_error = "scan was paused"
    elif scan_blocker == "zero_match":
        (vault_a / "empty-scope").mkdir()
        monkeypatch.setenv("WATCHER_SCOPE_GLOB", "empty-scope/**/*.md")
        expected_error = "healthy scope"
    else:
        original_write_receipt = registry_settings_rebind._write_receipt
        tripped = False

        def fail_once(path: Path, receipt: SettingsRebindWatcherReceipt) -> None:
            nonlocal tripped
            if not tripped:
                tripped = True
                raise RuntimeError("injected receipt write fault")
            original_write_receipt(path, receipt)

        monkeypatch.setattr(registry_settings_rebind, "_write_receipt", fail_once)

    if scan_blocker == "receipt_write":
        with pytest.raises(RuntimeError, match="injected receipt write fault"):
            registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    else:
        with pytest.raises(RegistryError, match=expected_error):
            registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    assert not _revision_receipt_path(tmp_path, 1).exists()

    if scan_blocker == "kill_switch":
        (tmp_path / "watcher.stop").unlink()
    elif scan_blocker == "zero_match":
        monkeypatch.delenv("WATCHER_SCOPE_GLOB")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    receipt_path = _revision_receipt_path(tmp_path, 1)
    assert str(vault_a / "recovery-retry.md") not in _event_paths(tmp_path)
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    assert str(vault_a / "recovery-retry.md") in _event_paths(tmp_path)
    first_bytes = receipt_path.read_bytes()
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert receipt_path.read_bytes() == first_bytes
    receipt = load_settings_rebind_watcher_receipt(receipt_path)
    assert receipt.evidence_kind == "first_adoption_recovery"
    assert receipt.recovery_scan is not None
    assert str(vault_a / "recovery-retry.md") in _event_paths(tmp_path)


def test_first_adoption_recovery_refuses_authority_change_during_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent durable authority change cannot be completed by recovery."""
    runtime, _vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    original_run_spec_tick = registry._run_spec_tick
    mutated = False

    def run_spec_tick_with_authority_change(*args: object, **kwargs: object):
        nonlocal mutated
        summary = original_run_spec_tick(*args, **kwargs)
        if not mutated:
            mutated = True
            current = runtime.open_settings_rebind_store().read()
            runtime.registry.set_settings_rebind_state(
                replace(
                    current,
                    desired_revision=2,
                    phase="prepared",
                    prior_binding_id="binding-a",
                    candidate_binding_id="binding-b",
                    reload_revision=0,
                    scalar_drain_revision=2,
                ).as_payload(),
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
        return summary

    monkeypatch.setattr(registry, "_run_spec_tick", run_spec_tick_with_authority_change)
    with pytest.raises(RegistryError, match="authority changed"):
        registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    assert not _revision_receipt_path(tmp_path, 1).exists()
    assert runtime.open_settings_rebind_store().read().candidate_binding_id == "binding-b"


def test_first_adoption_recovery_evidence_is_bound_to_current_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovery receipt for another candidate cannot satisfy foreground wait."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, _vault_b, _config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=2,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=2,
        scalar_drain_revision=2,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    observed = RebindScanReceipt(
        scan_kind="recovery",
        desired_revision=2,
        observed_at="2026-10-19T00:00:00Z",
        watcher_ticks={"ingest": 1},
    )
    _write_receipt(
        _revision_receipt_path(tmp_path, 2),
        SettingsRebindWatcherReceipt(
            desired_revision=2,
            prior_binding_id=None,
            candidate_binding_id="binding-b",
            stage="completed",
            buffer=(),
            acknowledgement=None,
            drain_receipt=None,
            resume_ready_at="2026-10-19T00:00:01Z",
            evidence_kind="first_adoption_recovery",
            recovery_scan=observed,
        ),
    )
    activation = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0,
    )

    with pytest.raises(RegistryError, match="does not match durable authority"):
        activation._wait_for_stage(committed, required_stage="completed")


def test_foreground_wait_requires_completed_first_adoption_recovery_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The foreground call site requires typed recovery evidence, not an empty proof."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, _vault_b, _config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    committed = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        committed.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    bad_payload = {
        "schema": "settings_rebind_watcher.v1",
        "desiredRevision": 1,
        "priorBindingId": None,
        "candidateBindingId": "binding-a",
        "stage": "completed",
        "buffer": [],
        "acknowledgement": None,
        "drainReceipt": None,
        "resumeReadyAt": "2026-10-19T00:00:01Z",
        "evidenceKind": "first_adoption_recovery",
        "recoveryScan": None,
    }
    bad_payload["checksum"] = hashlib.sha256(
        json.dumps(
            {key: item for key, item in bad_payload.items()},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()
    receipt_path = _revision_receipt_path(tmp_path, 1)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(bad_payload), encoding="utf-8")

    activation = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0,
    )
    with pytest.raises(RegistryError, match="incomplete or ambiguous"):
        activation.activate(
            selection=_selection_for(runtime, "binding-a"),
            candidate_binding_id="binding-a",
            candidate_root=_vault_a,
        )

    observed = RebindScanReceipt(
        scan_kind="recovery",
        desired_revision=1,
        observed_at="2026-10-19T00:00:00Z",
        watcher_ticks={"ingest": 1},
    )
    _write_receipt(
        receipt_path,
        SettingsRebindWatcherReceipt(
            desired_revision=1,
            prior_binding_id=None,
            candidate_binding_id="binding-a",
            stage="completed",
            buffer=(),
            acknowledgement=None,
            drain_receipt=None,
            resume_ready_at="2026-10-19T00:00:01Z",
            evidence_kind="first_adoption_recovery",
            recovery_scan=observed,
        ),
    )
    result = activation.activate(
        selection=_selection_for(runtime, "binding-a"),
        candidate_binding_id="binding-a",
        candidate_root=_vault_a,
    )
    assert result == committed


def test_enabled_static_root_watcher_refuses_first_selection_of_foreign_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644: a first selection of another root is refused without killing the watcher."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, vault_a, vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    _run_watcher_while_waiting(monkeypatch, config_path)

    with pytest.raises(RegistryError, match="did not reach acknowledged"):
        SettingsRebindActivation(
            runtime.registry,
            watcher_state_dir=tmp_path / "watcher-state",
            watcher_enabled=True,
            wait_timeout_seconds=0.2,
        ).activate(
            selection=_selection_for(runtime, "binding-b"),
            candidate_binding_id="binding-b",
            candidate_root=vault_b,
        )

    record = runtime.open_settings_rebind_store().read()
    assert record.phase == "cancelled"
    assert record.lifecycle_posture == "watcher"
    assert record.prior_binding_id is None
    assert record.candidate_binding_id is None
    assert runtime.registry.load().last_active_vault_ref is None
    assert not _revision_receipt_path(tmp_path, record.desired_revision).exists()

    # A cancelled first selection restores the never-bound posture: the
    # env-root watcher keeps scanning A instead of disabling itself.
    note = vault_a / "after-refusal.md"
    note.write_text("still watched\n", encoding="utf-8")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())
    event_paths = _event_paths(tmp_path)
    assert str(note) in event_paths
    assert not any(path.startswith(str(vault_b)) for path in event_paths if path)


def test_stranded_no_lifecycle_first_selection_converges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644: re-selecting a stranded no_lifecycle candidate commits the selection."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    stranded = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=2,
        phase="no_lifecycle",
        lifecycle_posture="no_lifecycle",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=0,
        scalar_drain_revision=2,
    )
    runtime.registry.set_settings_rebind_state(
        stranded.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    assert runtime.registry.load().last_active_vault_ref is None
    _run_watcher_while_waiting(monkeypatch, config_path)

    result = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0.5,
    ).activate(
        selection=_selection_for(runtime, "binding-a"),
        candidate_binding_id="binding-a",
        candidate_root=vault_a,
    )

    assert result.candidate_binding_id == "binding-a"
    assert result.reload_revision == result.desired_revision
    snapshot = runtime.registry.load()
    assert snapshot.last_active_vault_ref == snapshot.registrations["binding-a"].ref


def test_first_adoption_stays_stable_when_env_root_changes_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644 review: a completed first adoption is not re-judged against a new env root."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, vault_a, vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    _run_watcher_while_waiting(monkeypatch, config_path)
    SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0.5,
    ).activate(
        selection=_selection_for(runtime, "binding-a"),
        candidate_binding_id="binding-a",
        candidate_root=vault_a,
    )
    outbox_path = tmp_path / "index-outbox.jsonl"
    if outbox_path.exists():
        outbox_path.unlink()

    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault_b))
    note = vault_a / "after-env-drift.md"
    note.write_text("durable candidate wins\n", encoding="utf-8")
    registry.run_registry_once(config_path, ingest_changed_payload=observed_ingest_payload())

    heartbeat = json.loads(
        (tmp_path / "watcher-heartbeat.json").read_text(encoding="utf-8")
    )
    assert heartbeat["vault_path"] == str(vault_a)
    event_paths = _event_paths(tmp_path)
    assert str(note) in event_paths
    assert not any(path.startswith(str(vault_b)) for path in event_paths if path)


def test_cancelled_selection_after_cleared_default_keeps_watcher_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644 review: only a never-bound cancel restores the env-root posture."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False
    )
    cleared = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=1,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id="binding-a",
        candidate_binding_id=None,
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        cleared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    activation = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
    )
    activation.store.prepare(candidate_binding_id="binding-b")
    activation._cancel_before_commit(cleared, expected_candidate_binding_id="binding-b")

    record = runtime.open_settings_rebind_store().read()
    assert record.phase == "cancelled"
    assert record.lifecycle_posture == "watcher"
    assert record.prior_binding_id == "binding-a"
    assert record.candidate_binding_id is None
    # Older runtimes must still parse the cancelled record (rollback safety).
    SettingsRebindRecord.from_payload(record.as_payload())
    # A repeated cancel keeps the cleared binding as the restored prior.
    activation.store.prepare(candidate_binding_id="binding-b")
    activation._cancel_before_commit(record, expected_candidate_binding_id="binding-b")
    repeated = runtime.open_settings_rebind_store().read()
    assert repeated.phase == "cancelled"
    assert repeated.prior_binding_id == "binding-a"
    assert repeated.candidate_binding_id is None
    reconciler = DormantSettingsRebindReconciler(
        registry_path=runtime.registry.path,
        state_dir=tmp_path / "watcher-state",
    )
    cfg = registry.load_registry_config(config_path)
    assert reconciler.begin_cycle(cfg).mode == "stable"


def test_idle_watcher_is_not_rearmed_on_an_unmounted_configured_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6144 review: re-arm after CLEAR validates the configured root is usable."""
    import shutil

    runtime, vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False
    )
    # After a completed CLEAR the loop is idle; the configured root A then goes
    # missing while a default SET prepares its still-registered binding.
    prepared = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=1,
        phase="prepared",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        prepared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    # The long-lived loop loaded its config while A was mounted.
    cfg = registry.load_registry_config(config_path)
    cfg.enable = False
    shutil.rmtree(vault_a)
    reconciler = DormantSettingsRebindReconciler(
        registry_path=runtime.registry.path,
        state_dir=tmp_path / "watcher-state",
    )

    cycle = reconciler.begin_cycle(cfg)

    # Two identical missing paths compare equal, but a missing root is not usable:
    # the cycle stays refused and idle instead of re-arming a scan that would raise.
    assert cycle.mode == "refused"
    assert cfg.enable is False
    assert runtime.open_settings_rebind_store().read() == prepared


def test_idle_watcher_is_not_rearmed_onto_a_policy_disabled_configured_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6144 review: re-arm after CLEAR runs full candidate policy before scanning."""
    runtime, vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False
    )
    prepared = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=1,
        phase="prepared",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        prepared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    cfg = registry.load_registry_config(config_path)
    cfg.enable = False
    # The configured root stays mounted but its local settings now forbid watching.
    local_path = vault_a / "settings" / "local.md"
    settings_store = MarkdownSettingsStore()
    local_doc = settings_store.read(local_path)
    frontmatter = dict(local_doc.frontmatter)
    frontmatter["enableVaultWatcher"] = False
    settings_store.write_frontmatter(local_path, frontmatter, body=local_doc.body)
    reconciler = DormantSettingsRebindReconciler(
        registry_path=runtime.registry.path,
        state_dir=tmp_path / "watcher-state",
    )

    cycle = reconciler.begin_cycle(cfg)

    assert cycle.mode == "refused"
    assert cfg.enable is False
    assert runtime.open_settings_rebind_store().read() == prepared


def test_refused_first_tick_after_clear_keeps_old_root_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6510: a genuine foreign prepare cannot resurrect an enabled boot config."""
    from app.instance.default_vault import InstanceDefaultVaultService
    from app.instance.settings_rebind import SettingsRebindActivation
    from app.vault.manager import VaultManager
    from tests.integration.test_multi_vault_picker_context import _running_watcher

    runtime, vault_a, vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False
    )
    monkeypatch.setenv("SETTINGS_REBIND_WAIT_TIMEOUT_SECONDS", "10")
    reloads: list[Path] = []
    monkeypatch.setattr("app.settings.ingestion.ingest_settings", _record_reload(reloads))
    defaults = InstanceDefaultVaultService(
        runtime.registry,
        capability=STORAGE_MUTATION_CAPABILITY,
        emit_event=lambda _receipt: None,
    )
    with _running_watcher(config_path) as initial_errors:
        defaults.set("binding-a")
        assert defaults.clear().vault_binding_id is None
    assert not initial_errors
    cleared = runtime.open_settings_rebind_store().read()
    clear_receipt = load_settings_rebind_watcher_receipt(
        _revision_receipt_path(tmp_path, cleared.desired_revision)
    )
    assert cleared.phase == "committed"
    assert cleared.candidate_binding_id is None
    assert clear_receipt.stage == "completed"
    assert clear_receipt.candidate_binding_id is None
    before = runtime.registry.load()

    note = vault_a / "refused-first-tick.md"
    note.write_text("must remain unobserved until own-root adoption\n", encoding="utf-8")
    source_before = {root: _vault_file_bytes(root) for root in (vault_a, vault_b)}
    events_before = _event_paths(tmp_path)
    reloads.clear()
    first_tick_gate = threading.Event()
    first_tick_done = threading.Event()
    decisions: list[tuple[str, bool, bool]] = []
    summaries: list[dict[str, dict[str, object]]] = []
    source_calls: list[str] = []
    original_begin = DormantSettingsRebindReconciler.begin_cycle
    original_tick = registry.run_registry_once.__wrapped__
    original_wait = SettingsRebindActivation._wait_for_stage

    def observe_begin(reconciler, cfg):
        enabled_before = cfg.enable
        cycle = original_begin(reconciler, cfg)
        decisions.append((cycle.mode, enabled_before, cfg.enable))
        return cycle

    def observe_tick(*args, **kwargs):
        kwargs.setdefault("scheduled_feature_operations", _scheduled_feature_operations())
        result = original_tick(*args, **kwargs)
        summaries.append(result)
        return result

    def release_prepared_tick(activation, record, *, required_stage):
        if (
            required_stage == "acknowledged"
            and record.candidate_binding_id == "binding-b"
        ):
            # The real picker has prepared, and has released the ingress fence.
            # Only then allow the enabled, preloaded watcher into its first tick.
            assert record.phase == "prepared"
            assert record.prior_binding_id is None
            assert record.desired_revision == cleared.desired_revision + 1
            assert not first_tick_done.is_set()
            prepared_bytes = runtime.registry.path.read_bytes()
            first_tick_gate.set()
            assert first_tick_done.wait(timeout=5)
            assert runtime.registry.path.read_bytes() == prepared_bytes
        original_wait(activation, record, required_stage=required_stage)

    def observe_source_call(name, original):
        def call(*args, **kwargs):
            source_calls.append(name)
            return original(*args, **kwargs)

        return call

    monkeypatch.setattr(DormantSettingsRebindReconciler, "begin_cycle", observe_begin)
    monkeypatch.setattr(registry.run_registry_once, "__wrapped__", observe_tick)
    monkeypatch.setattr(SettingsRebindActivation, "_wait_for_stage", release_prepared_tick)
    monkeypatch.setattr(
        registry, "registry_scan_roots",
        observe_source_call("registry_scan_roots", registry.registry_scan_roots),
    )
    from app.cli import watcher as watcher_cli

    for name in (
        "scheduled_briefing_tick",
        "process_journal_reviews_tick",
        "run_scheduled_sync_tick",
    ):
        monkeypatch.setattr(watcher_cli, name, observe_source_call(name, getattr(watcher_cli, name)))

    with _running_watcher(
        config_path,
        long_lived=True,
        first_tick_gate=first_tick_gate,
        first_tick_done=first_tick_done,
    ) as watcher_errors:
        monkeypatch.setenv("SETTINGS_REBIND_WAIT_TIMEOUT_SECONDS", "0.2")
        with pytest.raises(RegistryError, match="did not reach acknowledged"):
            VaultManager().select_vault(vault_b)
        assert _event_paths(tmp_path) == events_before
        assert decisions[0] == ("refused", True, False)
        assert all(summary["ingest"]["disabled"] for summary in summaries)
        assert all(summary["ingest"]["scanned_files"] == 0 for summary in summaries)
        assert source_calls == reloads == []
        assert {root: _vault_file_bytes(root) for root in (vault_a, vault_b)} == source_before
        refused = runtime.open_settings_rebind_store().read()
        assert refused.phase == "cancelled"
        assert refused.prior_binding_id == "binding-a"
        assert refused.candidate_binding_id is None
        assert not _revision_receipt_path(tmp_path, refused.desired_revision).exists()
        after = runtime.registry.load()
        assert after.default_vault_binding_id == before.default_vault_binding_id is None
        assert after.last_active_vault_ref == before.last_active_vault_ref

        # The same running watcher can still re-adopt its configured root.
        monkeypatch.setenv("SETTINGS_REBIND_WAIT_TIMEOUT_SECONDS", "10")
        assert VaultManager().select_vault(vault_a).active_vault_path == str(vault_a)
        readopted = runtime.open_settings_rebind_store().read()
        receipt = load_settings_rebind_watcher_receipt(
            _revision_receipt_path(tmp_path, readopted.desired_revision)
        )
        assert readopted.phase == "committed"
        assert readopted.prior_binding_id is None
        assert receipt.stage == "completed"
        assert receipt.candidate_binding_id == "binding-a"
        assert str(note) in _event_paths(tmp_path)
    assert not watcher_errors


def test_restart_during_post_clear_selection_keeps_cleared_root_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6144 review: a restarted process derives CLEAR idleness from durable history."""
    runtime, vault_a, _vault_b, config_path = _fixture(
        tmp_path, monkeypatch, prepare=False
    )
    observed = RebindScanReceipt(
        scan_kind="pre_commit",
        desired_revision=1,
        observed_at="2026-10-16T00:00:00Z",
        watcher_ticks={},
    )
    # Revision 1 durably completed a default CLEAR of binding A ...
    _write_receipt(
        _revision_receipt_path(tmp_path, 1),
        SettingsRebindWatcherReceipt(
            desired_revision=1,
            prior_binding_id="binding-a",
            candidate_binding_id=None,
            stage="completed",
            buffer=(),
            acknowledgement=observed,
            drain_receipt=RebindScanReceipt(
                scan_kind="post_commit",
                desired_revision=1,
                observed_at="2026-10-16T00:00:01Z",
                watcher_ticks={},
            ),
            resume_ready_at="2026-10-16T00:00:02Z",
        ),
    )
    # ... and revision 2 now prepares a selection of B, while the process env
    # (WATCHER_VAULT_PATH) still names the cleared vault A.
    prepared = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=1,
        phase="prepared",
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-b",
        reload_revision=1,
        scalar_drain_revision=1,
    )
    runtime.registry.set_settings_rebind_state(
        prepared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    reloads: list[Path] = []
    monkeypatch.setattr("app.settings.ingestion.ingest_settings", _record_reload(reloads))
    (vault_a / "edited-after-clear.md").write_text("# edited\n", encoding="utf-8")

    registry.run_registry_forever(config_path, max_ticks=2, ingest_changed_payload=observed_ingest_payload())

    # Neither startup ingestion nor any refused cycle may observe the cleared root.
    assert reloads == []
    assert not any(path.startswith(str(vault_a)) for path in _event_paths(tmp_path))
    assert runtime.open_settings_rebind_store().read() == prepared


def test_stranded_no_lifecycle_default_set_commits_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5644 review: a default SET on the stranded record commits the default."""
    from app.instance.settings_rebind import SettingsRebindActivation

    runtime, _vault_a, _vault_b, config_path = _first_selection_fixture(
        tmp_path, monkeypatch
    )
    stranded = SettingsRebindRecord(
        desired_revision=2,
        applied_revision=2,
        phase="no_lifecycle",
        lifecycle_posture="no_lifecycle",
        prior_binding_id=None,
        candidate_binding_id="binding-a",
        reload_revision=0,
        scalar_drain_revision=2,
    )
    runtime.registry.set_settings_rebind_state(
        stranded.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    _run_watcher_while_waiting(monkeypatch, config_path)

    result = SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=tmp_path / "watcher-state",
        watcher_enabled=True,
        wait_timeout_seconds=0.5,
    ).activate_default(
        binding_id="binding-a",
        provenance="explicit_default_command",
        capability=STORAGE_MUTATION_CAPABILITY,
    )

    assert result.reload_revision == result.desired_revision
    snapshot = runtime.registry.load()
    assert snapshot.default_vault_binding_id == "binding-a"
    assert snapshot.last_active_vault_ref is None
