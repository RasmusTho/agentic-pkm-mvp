"""Dormant direct-composition handlers for governed archival operations.

This module intentionally does not install routes, discovery, GUI, MCP, or a
runtime singleton. Issue #5352 owns that later authenticated integration.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.archival.contracts import ArtifactClass, LivenessState, TransitionStage
from app.heimdal.archive_volume import ArchiveVolumeAuthority, ArchiveVolumePreEffectRefusal, ArchiveVolumeUnavailable
from app.heimdal.retention import RetentionWindowMissingError
from app.heimdal.local_archive import (
    OPERATION_RESTORE_SERVICE,
    ArchiveDegradedError,
    ArchiveVolumeRefusedError,
    OperationTargetRefused,
    run_single_record_archive_operation,
    run_single_record_restore_operation,
    resolve_operation_restore_target,
)

from .contracts import OperationRequest, OperationStatus
from .execution_kernel import ArchivalOperationReceipt, OwnerExecutionResult

ARCHIVE_OPERATION_ID = "artifact.archive"
RESTORE_OPERATION_ID = "artifact.restore"


@dataclass(frozen=True)
class ArchivalOperationServerConfig:
    """Server-origin configuration; never populated from an operation request."""

    config_root: Path
    channel: str
    vault_root: Path
    restore_service: str = OPERATION_RESTORE_SERVICE
    effect_check: Callable[[], None] | None = None
    archive_volume: ArchiveVolumeAuthority | None = None


def build_archival_operation_handlers(
    server_config: ArchivalOperationServerConfig,
) -> dict[str, Callable[[OperationRequest], OwnerExecutionResult]]:
    """Return dormant handlers for explicit direct kernel composition only."""
    return {
        ARCHIVE_OPERATION_ID: lambda request: _execute(request, server_config),
        RESTORE_OPERATION_ID: lambda request: _execute(request, server_config),
    }


def _execute(request: OperationRequest, config: ArchivalOperationServerConfig) -> OwnerExecutionResult:
    target = _source_target(request)
    if isinstance(target, OwnerExecutionResult):
        return target
    if type(request.expected_version) is not int or request.expected_version < 0:
        return OwnerExecutionResult(OperationStatus.CONFLICTED, warnings=("expected generation is required",))
    try:
        proof = resolve_operation_restore_target(target, service_reader=config.restore_service)
    except OperationTargetRefused as exc:
        return OwnerExecutionResult(OperationStatus.REJECTED, warnings=(str(exc),))
    except Exception:
        return OwnerExecutionResult.ambiguous()
    if proof.raw_ref != target:
        return OwnerExecutionResult(OperationStatus.CONFLICTED, warnings=("owner target proof does not match delegated target",))
    if request.expected_version != proof.generation:
        return OwnerExecutionResult(OperationStatus.CONFLICTED, warnings=("expected generation is stale",))
    try:
        if request.operation_id == ARCHIVE_OPERATION_ID:
            if config.archive_volume is None:
                raise ArchiveVolumeUnavailable("archive volume authority unavailable")
            result = run_single_record_archive_operation(proof, config_root=config.config_root, channel=config.channel, vault_root=config.vault_root, request_id=request.request_id, archive_volume=config.archive_volume, effect_check=config.effect_check)
        else:
            result = run_single_record_restore_operation(proof, service_reader=config.restore_service, request_id=request.request_id, effect_check=config.effect_check)
    except OperationTargetRefused as exc:
        return OwnerExecutionResult(OperationStatus.REJECTED, warnings=(str(exc),))
    except (ArchiveVolumeRefusedError, ArchiveVolumePreEffectRefusal, ArchiveVolumeUnavailable):
        return OwnerExecutionResult(OperationStatus.REJECTED, warnings=("archive_volume_refused",))
    except ArchiveDegradedError as exc:
        if exc.reason in {"record_outside_archive_window", "retention_policy_unavailable"}:
            return OwnerExecutionResult(OperationStatus.REJECTED, warnings=(exc.reason,))
        return OwnerExecutionResult.ambiguous()
    except RetentionWindowMissingError:
        return OwnerExecutionResult(OperationStatus.REJECTED, warnings=("retention_window_unavailable",))
    except Exception:
        return OwnerExecutionResult.ambiguous()
    return _map_owner_result(request, proof, result.transition)


def _source_target(request: OperationRequest) -> str | OwnerExecutionResult:
    if len(request.targets) != 1:
        return OwnerExecutionResult.failed("archival operation requires exactly one target")
    target = request.targets[0]
    try:
        artifact_class = ArtifactClass(str(target["artifact_class"]))
    except (KeyError, TypeError, ValueError):
        return OwnerExecutionResult(OperationStatus.NOT_SUPPORTED, warnings=("archival artifact class is unavailable",))
    if artifact_class is ArtifactClass.HUMAN:
        return OwnerExecutionResult(OperationStatus.NOT_SUPPORTED, warnings=("owner_decision_required:#5325",))
    if artifact_class in {ArtifactClass.DERIVED, ArtifactClass.RECEIPT}:
        return OwnerExecutionResult(OperationStatus.NOT_SUPPORTED, warnings=("archival mutation is not owned for artifact class",))
    raw_ref = target.get("artifact_id")
    if not isinstance(raw_ref, str) or not raw_ref or "raw_ref" in target:
        return OwnerExecutionResult.failed("source target requires artifact_id as the sole opaque raw_ref")
    return raw_ref


def _map_owner_result(request: OperationRequest, proof: Any, transition: Any) -> OwnerExecutionResult:
    receipt = getattr(transition, "receipt", None)
    stage = getattr(transition, "stage", None)
    liveness = getattr(getattr(transition, "liveness", None), "state", None)
    if stage is TransitionStage.CONFLICT or liveness is LivenessState.CONFLICT:
        return OwnerExecutionResult(OperationStatus.CONFLICTED, warnings=("owner transition conflicted",))
    if stage is TransitionStage.REFUSED or liveness is LivenessState.REFUSED:
        return OwnerExecutionResult(OperationStatus.REJECTED, warnings=("owner transition refused",))
    expected_stage = TransitionStage.RETIRED if request.operation_id == ARCHIVE_OPERATION_ID else TransitionStage.RESTORED
    if stage is not expected_stage or receipt is None:
        return OwnerExecutionResult.ambiguous()
    try:
        if (
            receipt.generation.value != proof.generation
            or receipt.artifact.owner_native_id.token != proof.artifact_id
            or receipt.policy_profile.value != "raw_evidence"
            or receipt.stage is not stage
            or receipt.liveness.state is not liveness
            or not any(reference.opaque_id.token == proof.representation_id for reference in receipt.representation_refs)
        ):
            return OwnerExecutionResult(OperationStatus.CONFLICTED, warnings=("owner receipt binding mismatch",))
        projection = ArchivalOperationReceipt(
            artifact_ref=receipt.artifact.owner_native_id.token,
            receipt_ref=receipt.receipt_ref.token,
            generation=receipt.generation.value,
            artifact_class=ArtifactClass.SOURCE,
            policy=receipt.policy_profile,
            stage=receipt.stage,
            liveness=receipt.liveness.state,
        )
    except (AttributeError, TypeError, ValueError):
        return OwnerExecutionResult.ambiguous()
    return OwnerExecutionResult.succeeded(
        effect_id=projection.receipt_ref,
        effect_receipt={"receipt_id": projection.receipt_ref, "archival": projection.to_dict()},
    )


__all__ = ["ARCHIVE_OPERATION_ID", "RESTORE_OPERATION_ID", "ArchivalOperationServerConfig", "build_archival_operation_handlers"]
