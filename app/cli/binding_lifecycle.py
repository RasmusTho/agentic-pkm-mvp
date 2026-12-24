"""CLI composition for instance binding lifecycle operations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import click

if TYPE_CHECKING:
    from app.instance.runtime import BindingLifecycleOperations, InstanceRegistryRuntime


def production_binding_lifecycle_operations() -> BindingLifecycleOperations:
    """Compose the canonical watcher/outbox adapters at the interaction boundary."""

    from functools import partial

    from app.cli.outbox_worker import production_outbox_handlers
    from app.instance.runtime import BindingLifecycleOperations
    from app.jobs.episodes_projection import rebuild_episodes_projection
    from app.standing_questions.projection import (
        QuestionsDirectoryMissingError,
        rebuild_standing_questions_projection,
    )
    from app.watcher.registry import ingest_vault_changed_payload
    from app.watcher.vault_watcher import _scan_md_files
    from app.workers.outbox_worker import drain_binding_outbox

    return BindingLifecycleOperations(
        scan_markdown_files=_scan_md_files,
        ingest_changed_payload=ingest_vault_changed_payload,
        drain_outbox=partial(drain_binding_outbox, handlers=production_outbox_handlers()),
        rebuild_episodes_projection=rebuild_episodes_projection,
        rebuild_standing_questions_projection=rebuild_standing_questions_projection,
        questions_directory_missing_error=QuestionsDirectoryMissingError,
    )


def _open_runtime(
    *,
    registry_path: Path,
    channel: str,
    host_global_root: Path,
    watcher_posture: str,
    watcher_state_dir: Path | None,
) -> InstanceRegistryRuntime:
    if watcher_posture == "running" and watcher_state_dir is None:
        raise ValueError("--watcher-posture running requires --watcher-state-dir")
    from app.instance.runtime import InstanceRegistryRuntime, InstanceStateLayout

    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout(
            root=registry_path.parent,
            channel_id=channel,
            registry_path=registry_path,
        ),
        host_global_root,
        binding_lifecycle_operations=production_binding_lifecycle_operations(),
        initialize_layout=False,
    )
    runtime.lifecycle_watcher_posture = {
        "enabled": watcher_posture == "running",
        "state_dir": watcher_state_dir,
    }
    return runtime


def _execute(
    *,
    consumer: str | None,
    registry_path: Path,
    channel: str,
    host_global_root: Path,
    watcher_posture: str,
    watcher_state_dir: Path | None,
    operation: Callable[[InstanceRegistryRuntime], dict[str, object]],
) -> None:
    from app.instance.background_authority import BackgroundAuthorityPreflightError
    from app.instance.vault_registry import RegistryError

    try:
        runtime = _open_runtime(
            registry_path=registry_path,
            channel=channel,
            host_global_root=host_global_root,
            watcher_posture=watcher_posture,
            watcher_state_dir=watcher_state_dir,
        )
        payload = operation(runtime)
    except (BackgroundAuthorityPreflightError, RegistryError, OSError, ValueError) as exc:
        detail: dict[str, object] = {
            "ok": False,
            "consumer": consumer,
            "error": str(exc),
        }
        action = getattr(exc, "provisioning_action", None)
        if action:
            detail["provisioning_action"] = action
        click.echo(json.dumps(detail, sort_keys=True))
        raise click.exceptions.Exit(1) from exc
    click.echo(json.dumps({"ok": True, "consumer": consumer, **payload}, sort_keys=True))


@click.command(name="binding-remove", help="Remove one production vault binding safely.")
@click.option("--registry-path", type=click.Path(path_type=Path), required=True)
@click.option("--channel", required=True)
@click.option("--host-global-root", type=click.Path(path_type=Path), required=True)
@click.option("--consumer", default=None)
@click.option("--watcher-posture", type=click.Choice(("running", "absent")), required=True)
@click.option("--watcher-state-dir", type=click.Path(path_type=Path), default=None)
@click.option("--vault-binding-id", required=True)
@click.option("--replacement-default-binding-id", default=None)
def binding_remove(
    registry_path: Path,
    channel: str,
    host_global_root: Path,
    consumer: str | None,
    watcher_posture: str,
    watcher_state_dir: Path | None,
    vault_binding_id: str,
    replacement_default_binding_id: str | None,
) -> None:
    def operation(runtime: InstanceRegistryRuntime) -> dict[str, object]:
        tombstone = runtime.remove(
            vault_binding_id,
            replacement_default_binding_id=replacement_default_binding_id,
        )
        return {
            "vault_binding_id": tombstone.vault_binding_id,
            "content_epoch": tombstone.content_epoch,
            "state": "removed",
        }

    _execute(
        consumer=consumer,
        registry_path=registry_path,
        channel=channel,
        host_global_root=host_global_root,
        watcher_posture=watcher_posture,
        watcher_state_dir=watcher_state_dir,
        operation=operation,
    )


@click.command(name="binding-reactivate", help="Reactivate and rebuild one removed vault binding.")
@click.option("--registry-path", type=click.Path(path_type=Path), required=True)
@click.option("--channel", required=True)
@click.option("--host-global-root", type=click.Path(path_type=Path), required=True)
@click.option("--consumer", default=None)
@click.option("--watcher-posture", type=click.Choice(("running", "absent")), required=True)
@click.option("--watcher-state-dir", type=click.Path(path_type=Path), default=None)
@click.option("--root", type=click.Path(path_type=Path), required=True)
def binding_reactivate(
    registry_path: Path,
    channel: str,
    host_global_root: Path,
    consumer: str | None,
    watcher_posture: str,
    watcher_state_dir: Path | None,
    root: Path,
) -> None:
    def operation(runtime: InstanceRegistryRuntime) -> dict[str, object]:
        registration = runtime.reactivate_removed(root)
        return {
            "vault_binding_id": registration.vault_binding_id,
            "content_epoch": registration.extensions.get("contentEpoch"),
            "state": "healthy",
        }

    _execute(
        consumer=consumer,
        registry_path=registry_path,
        channel=channel,
        host_global_root=host_global_root,
        watcher_posture=watcher_posture,
        watcher_state_dir=watcher_state_dir,
        operation=operation,
    )


@click.command(name="binding-lifecycle-recover", help="Resume interrupted binding lifecycle operations.")
@click.option("--registry-path", type=click.Path(path_type=Path), required=True)
@click.option("--channel", required=True)
@click.option("--host-global-root", type=click.Path(path_type=Path), required=True)
@click.option("--consumer", default=None)
@click.option("--watcher-posture", type=click.Choice(("running", "absent")), required=True)
@click.option("--watcher-state-dir", type=click.Path(path_type=Path), default=None)
def binding_lifecycle_recover(
    registry_path: Path,
    channel: str,
    host_global_root: Path,
    consumer: str | None,
    watcher_posture: str,
    watcher_state_dir: Path | None,
) -> None:
    def operation(runtime: InstanceRegistryRuntime) -> dict[str, object]:
        removal = runtime.recover_removal()
        reactivation = runtime.recover_reactivation()
        relocation = runtime.recover_relocation()
        return {
            "recovered_removal": None if removal is None else removal.vault_binding_id,
            "recovered_reactivation": (
                None if reactivation is None else reactivation.vault_binding_id
            ),
            "recovered_relocation": None if relocation is None else relocation.vault_binding_id,
        }

    _execute(
        consumer=consumer,
        registry_path=registry_path,
        channel=channel,
        host_global_root=host_global_root,
        watcher_posture=watcher_posture,
        watcher_state_dir=watcher_state_dir,
        operation=operation,
    )


__all__ = [
    "binding_lifecycle_recover",
    "binding_reactivate",
    "binding_remove",
    "production_binding_lifecycle_operations",
]
