"""Watcher scheduled-feature composition and substitution contract for #6917."""

from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

from dataclasses import replace
from datetime import date, datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.watcher import registry
from app.watcher.registry import (
    BriefingTickCadence,
    RegistryConfig,
    ScheduledFeatureOperations,
    SyncTickCadence,
)


_FEATURE_PROVIDERS = (
    "app.briefing.trigger",
    "app.knowledge_acquisition.sync_runtime",
    "app.journaling.review",
)


class _Context:
    def __init__(self, path: str | None, *, status: str = "selected") -> None:
        self.status = status
        self.active_vault_path = path


class _SyncOutcome:
    def __init__(self, reason: str) -> None:
        self.reason = reason

    def as_dict(self) -> dict[str, str]:
        return {"reason": self.reason}


def _config(tmp_path: Path, *, enable: bool = True) -> RegistryConfig:
    return RegistryConfig(
        enable=enable,
        outbox_path=tmp_path / "outbox.jsonl",
        vault_path=tmp_path / "vault",
        scope_glob="*.md,**/*.md",
        debounce_ms=0,
        rate_limit_per_min=30,
        state_dir=tmp_path / "state",
        heartbeat_path=tmp_path / "heartbeat.json",
        config_path=tmp_path / "watchers.yaml",
        summary_interval=0,
        stop_file=tmp_path / "STOP",
        tick_sleep_seconds=0.1,
        tick_log_path=tmp_path / "ticks.jsonl",
        max_scanned_files_per_tick=10,
        max_bytes_read_per_tick=10_000,
        max_elapsed_ms_per_tick=1_000,
        max_bad_ticks=3,
        bad_tick_backoff_seconds=1.0,
        specs=[],
    )


def _run_cycle(
    cfg: RegistryConfig,
    operations: ScheduledFeatureOperations,
    *,
    now: float,
    briefing_cadence: BriefingTickCadence | None = None,
    sync_cadence: SyncTickCadence | None = None,
) -> dict[str, dict[str, object]]:
    return registry._run_registry_cycle(
        cfg,
        None,
        states={},
        now=now,
        briefing_cadence=briefing_cadence or BriefingTickCadence(),
        process_panel_notes_inline=False,
        sync_cadence=sync_cadence or SyncTickCadence(),
        scheduled_feature_operations=operations,
        ingest_changed_payload=observed_ingest_payload(),
    )


def test_scheduled_features_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp

    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    registry_source = Path(registry.__file__).read_text(encoding="utf-8")
    for provider in _FEATURE_PROVIDERS:
        assert graph.get_import_details(
            importer="app.watcher.registry", imported=provider
        ) == []
        assert provider not in registry_source, f"registry retained a hidden reference to {provider}"

    fixture_root = tmp_path / "import-fixture"
    fixture = fixture_root / "scheduled_fixture"
    (fixture / "nested").mkdir(parents=True)
    (fixture / "__init__.py").write_text("", encoding="utf-8")
    (fixture / "nested" / "__init__.py").write_text("", encoding="utf-8")
    (fixture / "consumer.py").write_text("", encoding="utf-8")
    (fixture / "provider_qualified.py").write_text(
        "import scheduled_fixture.consumer as consumer\n", encoding="utf-8"
    )
    (fixture / "provider_fromlist.py").write_text(
        "from scheduled_fixture import consumer\n", encoding="utf-8"
    )
    (fixture / "nested" / "provider_relative.py").write_text(
        "from .. import consumer\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(fixture_root))
    injected_graph = grimp.build_graph("scheduled_fixture", cache_dir=None)
    for importer in (
        "scheduled_fixture.provider_qualified",
        "scheduled_fixture.provider_fromlist",
        "scheduled_fixture.nested.provider_relative",
    ):
        assert injected_graph.get_import_details(
            importer=importer, imported="scheduled_fixture.consumer"
        ), f"Grimp missed injected return import from {importer}"

    from app.briefing.trigger import scheduled_briefing_tick
    from app.journaling.review import process_journal_reviews_tick
    from app.knowledge_acquisition.sync_runtime import run_scheduled_sync_tick
    from app.cli import watcher as watcher_cli

    cfg = _config(tmp_path)
    monkeypatch.setattr(watcher_cli, "configure_json_logging", lambda: None)
    monkeypatch.setattr(watcher_cli, "_validate_settings_or_exit", lambda: None)
    monkeypatch.setattr(watcher_cli, "load_registry_config", lambda _path: cfg)
    composed: dict[str, Any] = {}

    def capture_run(_path: Path, **kwargs: Any) -> None:
        composed.update(kwargs)

    monkeypatch.setattr(watcher_cli, "run_registry_forever", capture_run)
    assert watcher_cli.watcher_run.callback is not None
    watcher_cli.watcher_run.callback(cfg.config_path, max_ticks=1)
    cli_operations = composed["scheduled_feature_operations"]
    assert cli_operations.briefing_tick is scheduled_briefing_tick
    from app.ops.host_secret_bootstrap import load_runtime_secret_values

    assert isinstance(cli_operations.youtube_sync_tick, partial)
    assert cli_operations.youtube_sync_tick.func is run_scheduled_sync_tick
    assert cli_operations.youtube_sync_tick.args == ()
    assert cli_operations.youtube_sync_tick.keywords == {
        "runtime_secret_lookup": load_runtime_secret_values
    }
    assert cli_operations.journal_review_tick is process_journal_reviews_tick

    context = _Context(str(cfg.vault_path))
    monkeypatch.setattr(registry, "VaultManager", lambda: SimpleNamespace(
        validate_vault=lambda path: context if path == cfg.vault_path else None
    ))
    monkeypatch.setattr(registry, "_enter_background_lifecycle_fence", lambda *_args: None)

    def operations_for(prefix: str) -> tuple[ScheduledFeatureOperations, list[tuple[str, dict[str, Any]]]]:
        calls: list[tuple[str, dict[str, Any]]] = []

        def briefing(**kwargs: Any) -> Any:
            calls.append((f"{prefix}:briefing", kwargs))
            return SimpleNamespace(
                triggered=False,
                reason=f"{prefix}_briefing",
                briefing_date=date(2026, 12, 23),
            )

        def sync(**kwargs: Any) -> _SyncOutcome:
            calls.append((f"{prefix}:sync", kwargs))
            return _SyncOutcome(f"{prefix}_sync")

        def journal(**kwargs: Any) -> Any:
            calls.append((f"{prefix}:journal", kwargs))
            return SimpleNamespace(
                scanned_dates=("2026-12-23",), materialized=1, pending=0
            )

        return ScheduledFeatureOperations(briefing, sync, journal), calls

    base, base_calls = operations_for("base")
    now = 1_798_056_000.0
    baseline_summary = _run_cycle(cfg, base, now=now)
    assert [name for name, _ in base_calls] == [
        "base:briefing",
        "base:sync",
        "base:journal",
    ]
    assert baseline_summary["briefing"]["reason"] == "base_briefing"
    assert baseline_summary["youtube_sync"]["reason"] == "base_sync"
    assert baseline_summary["journal_review"] == {
        "scanned": 1,
        "materialized": 1,
        "pending": 0,
        "reason": "processed",
    }
    assert base_calls[0][1] == {
        "vault_context": context,
        "now": datetime.fromtimestamp(now, tz=timezone.utc),
    }
    assert base_calls[1][1] == {"vault_context": context}
    assert base_calls[2][1] == {
        "vault_context": context,
        "outbox_path": cfg.state_dir / "journal-review-outbox.jsonl",
    }

    replacements = (
        ("briefing_tick", "replacement:briefing", "briefing"),
        ("youtube_sync_tick", "replacement:sync", "youtube_sync"),
        ("journal_review_tick", "replacement:journal", "journal_review"),
    )
    for field_name, replacement_name, summary_name in replacements:
        replacement_calls: list[tuple[str, dict[str, Any]]] = []

        def replacement(**kwargs: Any) -> Any:
            replacement_calls.append((replacement_name, kwargs))
            if summary_name == "briefing":
                return SimpleNamespace(
                    triggered=False,
                    reason="replacement_provider",
                    briefing_date=date(2026, 12, 23),
                )
            if summary_name == "youtube_sync":
                return _SyncOutcome("replacement_provider")
            return SimpleNamespace(
                scanned_dates=(), materialized=0, pending=0
            )

        substituted = replace(base, **{field_name: replacement})
        calls: list[tuple[str, dict[str, Any]]] = []

        def observe(name: str, operation: Any) -> Any:
            def wrapped(**kwargs: Any) -> Any:
                calls.append((name, kwargs))
                return operation(**kwargs)

            return wrapped

        observed = ScheduledFeatureOperations(
            observe("briefing", substituted.briefing_tick),
            observe("sync", substituted.youtube_sync_tick),
            observe("journal", substituted.journal_review_tick),
        )
        summary = _run_cycle(cfg, observed, now=now)
        assert [name for name, _ in calls] == ["briefing", "sync", "journal"]
        assert len(replacement_calls) == 1
        assert replacement_calls[0][1]["vault_context"] is context
        if summary_name == "journal_review":
            assert summary[summary_name]["scanned"] == 0
            assert summary[summary_name]["reason"] == "processed"
        else:
            assert summary[summary_name]["reason"] == "replacement_provider"


def test_scheduled_features_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    context = _Context(str(cfg.vault_path))
    contexts: list[_Context] = [context]
    monkeypatch.setattr(
        registry,
        "VaultManager",
        lambda: SimpleNamespace(validate_vault=lambda _path: contexts[-1]),
    )
    monkeypatch.setattr(registry, "_enter_background_lifecycle_fence", lambda *_args: None)

    calls: list[tuple[str, dict[str, Any]]] = []

    def briefing(**kwargs: Any) -> Any:
        calls.append(("briefing", kwargs))
        return SimpleNamespace(
            triggered=False, reason="outside_scheduled_window", briefing_date=date(2026, 12, 23)
        )

    def sync(**kwargs: Any) -> _SyncOutcome:
        calls.append(("sync", kwargs))
        raise RuntimeError("sync provider unavailable")

    def journal(**kwargs: Any) -> Any:
        calls.append(("journal", kwargs))
        return SimpleNamespace(scanned_dates=(), materialized=0, pending=0)

    operations = ScheduledFeatureOperations(briefing, sync, journal)
    disabled = replace(cfg, enable=False)
    disabled_summary = _run_cycle(disabled, operations, now=1_000.0)
    assert calls == []
    assert {summary["reason"] for summary in disabled_summary.values()} == {
        "watcher_disabled"
    }

    cfg.stop_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.stop_file.write_text("stop", encoding="utf-8")
    stopped_summary = _run_cycle(cfg, operations, now=1_000.0)
    assert calls == []
    assert {summary["reason"] for summary in stopped_summary.values()} == {
        "watcher_paused"
    }
    cfg.stop_file.unlink()

    contexts.append(_Context(None, status="none"))
    missing_summary = _run_cycle(cfg, operations, now=1_000.0)
    assert [name for name, _ in calls] == ["briefing"]
    assert calls[0][1]["vault_context"] is contexts[-1]
    assert missing_summary["youtube_sync"]["reason"] == "vault_not_selected"
    assert missing_summary["journal_review"]["reason"] == "vault_not_selected"

    contexts.append(context)
    calls.clear()
    briefing_cadence = BriefingTickCadence(interval_seconds=60.0)
    sync_cadence = SyncTickCadence(interval_seconds=60.0)
    first = _run_cycle(
        cfg,
        operations,
        now=2_000.0,
        briefing_cadence=briefing_cadence,
        sync_cadence=sync_cadence,
    )
    second = _run_cycle(
        cfg,
        operations,
        now=2_001.0,
        briefing_cadence=briefing_cadence,
        sync_cadence=sync_cadence,
    )
    assert [name for name, _ in calls] == ["briefing", "sync", "journal", "journal"]
    assert first["youtube_sync"]["reason"] == "sync_failed"
    assert "sync provider unavailable" in first["youtube_sync"]["error"]
    assert second["briefing"]["reason"] == "cadence_not_due"
    assert second["youtube_sync"]["reason"] == "cadence_not_due"
    assert first["journal_review"]["scanned"] == 0
    assert second["journal_review"]["scanned"] == 0
