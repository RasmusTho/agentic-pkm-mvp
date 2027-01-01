from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path

import click

from app.briefing.trigger import scheduled_briefing_tick
from app.cli import process_restart
from app.heimdal.screen_control import legacy_screen_retention, revoke_screen_control_grants
from app.journaling.review import process_journal_reviews_tick
from app.knowledge_acquisition.sync_runtime import run_scheduled_sync_tick
from app.observability.logging_setup import configure_json_logging
from app.ops.host_secret_bootstrap import load_runtime_secret_values
from app.runtime.runtime_loop import OutboxPathError, _resolve_watcher_run_log, resolve_outbox_path
from app.settings.tiering import require_lab_profile
from app.settings.validate import validate_settings
from app.vault.manager import VaultManager
from app.watcher.config import WatcherConfig
from app.watcher.events import emit_watcher_run_event
from app.watcher.registry import (
    DEFAULT_REGISTRY_CONFIG_PATH,
    ScheduledFeatureOperations,
    ingest_vault_changed_payload,
    load_registry_config,
    run_registry_forever,
)
from app.watcher.vault_watcher import run_watcher_daemon, run_watcher_tick
from app.watcher.watcher import run_once as watcher_run_once

_TRUE_VALUES = {"1", "true", "yes", "on"}


def question_observation_operations():
    from app.instance.compatibility_binding import compatibility_binding_for_root
    from app.standing_questions.evidence_matching import run_standing_questions_tick
    from app.standing_questions.projection import rebuild_standing_questions_projection
    from app.standing_questions.watcher_observations import (
        is_standing_question_note_path, standing_question_tick_inputs,
    )
    from app.watcher.vault_watcher import QuestionObservationOperations

    return QuestionObservationOperations(
        tick_inputs=standing_question_tick_inputs,
        is_note_path=is_standing_question_note_path,
        run_tick=run_standing_questions_tick,
        rebuild_projection=rebuild_standing_questions_projection,
        binding_for_root=compatibility_binding_for_root,
    )


def observed_ingest_payload():
    from app.episode_debrief.evidence import commitment_fingerprint_from_bytes

    return partial(ingest_vault_changed_payload, fingerprint=commitment_fingerprint_from_bytes)


def _as_bool(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in _TRUE_VALUES


def _watcher_enable_raw_set() -> bool:
    """True when WATCHER_ENABLE is genuinely set to a truthy value.

    Distinguishes "operator never enabled the watcher" (WATCHER_ENABLE unset
    or falsy) from "enable was force-flipped off by the #2005 vault-idle
    contract" (`cfg.enable is False` even though WATCHER_ENABLE=1). Only the
    former is a real misconfiguration worth exiting on; the latter must idle
    (#2992).
    """
    return _as_bool(os.getenv("WATCHER_ENABLE"))


def _vault_idle_reason(vault_path: Path) -> str:
    """Describe why the watcher is idling, naming the actual vault status.

    Never names WATCHER_ENABLE — by the time this is called we already know
    WATCHER_ENABLE was truthy, so the cause is the vault, not the env var.
    """
    vault_raw = (os.getenv("WATCHER_VAULT_PATH") or "").strip()
    if not vault_raw:
        return "no vault bound (WATCHER_VAULT_PATH unset)"
    status = VaultManager().validate_vault(vault_path).status
    return f"vault status={status} path={vault_path}"


def _echo_summary(summary: dict) -> None:
    parts = [
        f"changed={summary['changed']}",
        f"ingest_attempted={summary['ingest_attempted']}",
        f"ingested={summary['ingested']}",
        f"panel_candidates={summary['panel_candidates']}",
        f"panel_runs={summary['panel_runs']}",
        f"panel_promotions={summary['panel_promotions']}",
        f"applied_actions={summary.get('applied_actions', 0)}",
        f"skipped_policy={summary['panel_skipped_policy']}",
        f"skipped_limit={summary['panel_skipped_limit']}",
        f"skipped_auto_exec={summary.get('panel_skipped_auto_exec', 0)}",
        f"skipped_dedup={summary.get('skipped_dedup', 0)}",
        f"skipped_idempotent={summary.get('skipped_idempotent', 0)}",
        f"skipped_writes_blocked={summary.get('skipped_writes_blocked', 0)}",
        f"errors={summary['errors']}",
        f"dry_run={summary['dry_run']}",
        f"limit_exceeded={summary['limit_exceeded']}",
    ]
    click.echo("Watcher summary: " + " ".join(parts))

def _validate_settings_or_exit() -> None:
    issues = validate_settings()
    if issues:
        raise click.ClickException(f"settings validate failed: {len(issues)} issue(s)")

@click.group(name="watcher", help="Live watcher controls with scope, kill switch, and rate limits.")
def watcher_group() -> None:
    ...

@watcher_group.command(
    name="once",
    help="Run a single watcher scan respecting scope, debounce, and rate limits.",
)
def watcher_once() -> None:
    # Process-level structured logging (#3895): JSON lines on stdout with
    # span-schema field names (trace_id, status, extra).
    configure_json_logging()
    _validate_settings_or_exit()
    try:
        cfg = WatcherConfig.from_env(ingest_selected_vault=True)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if not cfg.enable:
        if not _watcher_enable_raw_set():
            raise click.ClickException("WATCHER_ENABLE=1 required; export env and try again.")
        # WATCHER_ENABLE=1 but enable was force-flipped off by the #2005
        # vault-idle contract (no vault bound / uninitialized vault). Idle
        # instead of exiting; name the actual vault cause.
        click.echo(f"watcher idle: {_vault_idle_reason(cfg.vault_path)}; no scan performed.")
        return

    scope_env = (os.getenv("WATCHER_SCOPE_GLOB") or "").strip()
    provenance = "env:WATCHER_SCOPE_GLOB" if scope_env else "default:vaultwide"
    click.echo(
        "watcher scope resolved "
        f"vault_path={cfg.vault_path} scope_glob={cfg.scope_glob} provenance={provenance} inbox_source="
    )

    summary = watcher_run_once(
        cfg,
        legacy_screen_retention_reader=legacy_screen_retention,
        screen_control_grant_revoker=revoke_screen_control_grants,
    )
    click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary.get("kill_switch") or summary.get("backoff_active") or summary.get("errors"):
        raise SystemExit(1)

@watcher_group.command(
    name="run",
    help="Production-facing registry watcher: run the canonical watcher loop continuously with operator summaries (prod/dev environments).",
)
@click.option(
    "--config",
    type=click.Path(path_type=Path),
    default=DEFAULT_REGISTRY_CONFIG_PATH,
    show_default=True,
    help="Watcher registry config file.",
)
@click.option(
    "--max-ticks",
    type=int,
    default=None,
    help="Optional safety: stop after N ticks (defaults to run forever).",
)
def watcher_run(config: Path, max_ticks: int | None) -> None:
    if max_ticks is None and process_restart.enabled():
        configure_json_logging()
        process_restart.run_with_restart("watcher", partial(_run_watcher, config, max_ticks))
        return
    _run_watcher(config, max_ticks)


def _run_watcher(config: Path, max_ticks: int | None) -> None:
    # Process-level structured logging (#3895): the watcher container runs
    # `python -m app.cli watcher run` (docker-compose.yaml / Makefile), so
    # this is the watcher process's logging setup boundary.
    configure_json_logging()
    _validate_settings_or_exit()
    try:
        cfg = load_registry_config(config)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if not cfg.enable:
        if not _watcher_enable_raw_set():
            raise click.ClickException("WATCHER_ENABLE=1 required; export env and try again.")
        # WATCHER_ENABLE=1 but enable was force-flipped off by the #2005
        # vault-idle contract (no vault bound / uninitialized vault). Idle —
        # stay up and tick idle rather than crash-exit — and name the actual
        # vault cause, not the env var.
        click.echo(f"watcher idle: {_vault_idle_reason(cfg.vault_path)}; staying up without scanning.")

    scope_env = (os.getenv("WATCHER_SCOPE_GLOB") or "").strip()
    provenance = "env:WATCHER_SCOPE_GLOB" if scope_env else "default:vaultwide"
    click.echo(
        "watcher scope resolved "
        f"vault_path={cfg.vault_path} scope_glob={cfg.scope_glob} provenance={provenance} inbox_source="
    )

    watcher_names = ", ".join(spec.name for spec in cfg.specs)
    click.echo(
        "watcher registry: "
        f"config={cfg.config_path} vault={cfg.vault_path} outbox={cfg.outbox_path} "
        f"watchers=[{watcher_names}] stop_file={cfg.stop_file} tick_sleep={cfg.tick_sleep_seconds}"
    )

    try:
        run_registry_forever(
            cfg.config_path,
            max_ticks=max_ticks,
            legacy_screen_retention_reader=legacy_screen_retention,
            screen_control_grant_revoker=revoke_screen_control_grants,
            ingest_changed_payload=observed_ingest_payload(),
            scheduled_feature_operations=ScheduledFeatureOperations(
                briefing_tick=scheduled_briefing_tick,
                youtube_sync_tick=partial(
                    run_scheduled_sync_tick, runtime_secret_lookup=load_runtime_secret_values
                ),
                journal_review_tick=process_journal_reviews_tick,
            ),
        )
    except KeyboardInterrupt:
        click.echo("watcher: stopped via keyboard interrupt")

@click.command(
    name="vault-watcher-run",
    help=(
        "Dev-only single-shot snapshot watcher (requires PKM_ENVIRONMENT=dev or PKM_SETTINGS_PROFILE=lab): "
        "detects changed notes via snapshot, ingests them, and optionally runs PanelAgent runtime. "
        "Use `watcher run` for production operation."
    ),
)
@click.option(
    "--vault-root",
    type=click.Path(path_type=Path),
    default=None,
    help="Vault root (defaults to VAULT_ROOT or DEFAULT_VAULT_ROOT).",
)
@click.option(
    "--snapshot-path",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Snapshot file path (stores path→mtime). "
        "Defaults to <vault>/.agentic-pkm/vault_watcher_state.json."
    ),
)
@click.option("--skip-panel", is_flag=True, help="Skip running PanelAgent runtime.")
@click.option(
    "--emit-only",
    is_flag=True,
    help="Only emit panel.intent.created for panels (skip runtime) when panel runs are enabled.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Preview changed notes without running ingest or panel runtime.",
)
@click.option(
    "--max-notes",
    type=int,
    default=50,
    show_default=True,
    help=(
        "Maximum number of changed notes to process; if exceeded, "
        "watcher aborts unless --force is set."
    ),
)
@click.option("--force", is_flag=True, help="Override max-notes safety guard.")
def vault_watcher_run(
    vault_root: Path | None,
    snapshot_path: Path | None,
    skip_panel: bool,
    emit_only: bool,
    dry_run: bool,
    max_notes: int,
    force: bool,
) -> None:
    try:
        require_lab_profile(command_name="vault-watcher-run")
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    from app.cli import _resolve_vault_root_path

    resolved = _resolve_vault_root_path(vault_root, allow_env=True, fallback_to_default=True)
    if resolved is None:
        raise click.BadParameter("Vault root could not be resolved.")
    if not resolved.exists() or not resolved.is_dir():
        raise click.BadParameter(f"Vault root not found or not a directory: {resolved}")
    try:
        outbox_path = resolve_outbox_path(None)
    except OutboxPathError as exc:
        raise click.ClickException(str(exc)) from exc

    summary, messages = run_watcher_tick(
        vault_root=resolved,
        snapshot_path=snapshot_path,
        skip_panel=skip_panel,
        emit_only=emit_only,
        dry_run=dry_run,
        max_notes=max_notes,
        force=force,
        outbox_path=outbox_path,
        question_operations=question_observation_operations(),
    )
    for msg in messages:
        click.echo(msg)

    if not summary.get("limit_exceeded") and not dry_run:
        emit_watcher_run_event(
            summary,
            vault_root=resolved,
            snapshot_path=summary.get("snapshot_path") or snapshot_path,
            telemetry_log_path=_resolve_watcher_run_log(None, resolved),
            trigger="vault_watcher_run",
        )

    if summary.get("limit_exceeded"):
        _echo_summary(summary)
        raise SystemExit(1)

    _echo_summary(summary)
    if summary.get("errors", 0) > 0:
        raise SystemExit(1)

@click.command(
    name="vault-watcher-daemon",
    help=(
        "Dev-only snapshot daemon (requires PKM_ENVIRONMENT=dev or PKM_SETTINGS_PROFILE=lab): "
        "polls for changed notes and runs ingest/panel. "
        "Use `watcher run` for production operation."
    ),
)
@click.option(
    "--vault-root",
    type=click.Path(path_type=Path),
    default=None,
    help="Vault root (defaults to VAULT_ROOT or DEFAULT_VAULT_ROOT).",
)
@click.option(
    "--snapshot-path",
    type=click.Path(path_type=Path),
    default=Path("/state/vault_watcher_state.json"),
    help=(
        "Snapshot file path (stores path→mtime). "
        "Defaults to /state/vault_watcher_state.json in Docker."
    ),
)
@click.option("--skip-panel", is_flag=True, help="Skip running PanelAgent runtime.")
@click.option(
    "--emit-only",
    is_flag=True,
    help="Only emit panel.intent.created for panels (skip runtime) when panel runs are enabled.",
)
@click.option(
    "--poll-seconds",
    type=int,
    default=30,
    show_default=True,
    help="Delay between polls when no changes are detected.",
)
@click.option(
    "--cooldown-seconds",
    type=int,
    default=10,
    show_default=True,
    help="Delay after a run with changes to avoid rapid reprocessing on mounted volumes.",
)
@click.option(
    "--max-notes",
    type=int,
    default=50,
    show_default=True,
    help=(
        "Maximum number of changed notes to process; if exceeded, "
        "watcher aborts unless --force is set."
    ),
)
@click.option("--force", is_flag=True, help="Override max-notes safety guard.")
def vault_watcher_daemon(
    vault_root: Path | None,
    snapshot_path: Path | None,
    skip_panel: bool,
    emit_only: bool,
    poll_seconds: int,
    cooldown_seconds: int,
    max_notes: int,
    force: bool,
) -> None:
    try:
        require_lab_profile(command_name="vault-watcher-daemon")
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    from app.cli import _resolve_vault_root_path

    resolved = _resolve_vault_root_path(vault_root, allow_env=True, fallback_to_default=True)
    if resolved is None:
        raise click.BadParameter("Vault root could not be resolved.")
    if not resolved.exists() or not resolved.is_dir():
        raise click.BadParameter(f"Vault root not found or not a directory: {resolved}")
    try:
        outbox_path = resolve_outbox_path(None)
    except OutboxPathError as exc:
        raise click.ClickException(str(exc)) from exc

    def _log(summary: dict, messages: list[str]) -> None:
        for msg in messages:
            click.echo(msg)
        _echo_summary(summary)

    run_watcher_daemon(
        vault_root=resolved,
        snapshot_path=snapshot_path,
        skip_panel=skip_panel,
        emit_only=emit_only,
        dry_run=False,
        max_notes=max_notes,
        force=force,
        poll_seconds=poll_seconds,
        cooldown_seconds=cooldown_seconds,
        on_tick=_log,
        outbox_path=outbox_path,
        question_operations=question_observation_operations(),
    )

__all__ = ["vault_watcher_run", "vault_watcher_daemon", "watcher_group"]
