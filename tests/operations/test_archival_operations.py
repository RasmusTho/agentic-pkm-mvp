from pathlib import Path
from types import SimpleNamespace
from dataclasses import fields
from contextlib import nullcontext

import pytest

from app.ops import heimdal_cold_volume
from app.archival.contracts import ArtifactClass, Liveness, LivenessState, OpaqueReference, PolicyProfile, TransitionStage
from app.operations import InMemoryReceiptStore, OperationContext, OperationExecutionKernel, OperationRequest, OperationStatus, PolicyDecision
from app.operations.archival_operations import ARCHIVE_OPERATION_ID, RESTORE_OPERATION_ID, ArchivalOperationServerConfig, build_archival_operation_handlers
from app.heimdal.raw_read_gate import OperationTargetProof
from app.heimdal import local_archive
from app.heimdal.local_archive import ArchiveDegradedError, ArchiveVolumeRefusedError
from app.heimdal.retention import RetentionWindowMissingError


def _request(operation_id: str, *, request_id: str = "request-1", version: object = 7, artifact_class: ArtifactClass = ArtifactClass.SOURCE) -> OperationRequest:
    return OperationRequest(operation_id, request_id, OperationContext("vault", "gen-1"), targets=({"artifact_class": artifact_class.value, "artifact_id": "raw-ref-raw-1"},), expected_version=version)  # type: ignore[arg-type]


def _delegation(operation_id: str) -> dict[str, object]:
    return {"active_context_ref": "vault", "vault_generation": "gen-1", "operation_ids": [operation_id], "policy_version": "policy-1", "principal": "owner", "client": "test", "surface": "test", "receipt_ref": "delegation-1", "authority_class": "governed_effect", "target_ids": ["raw-ref-raw-1"], "max_targets": 1, "allowed_effects": [operation_id], "expires_at": 4102444800, "revoked": False}


def _kernel(config: ArchivalOperationServerConfig) -> OperationExecutionKernel:
    return OperationExecutionKernel(context_resolver=lambda _context: True, policy_evaluator=lambda _request, _delegation: PolicyDecision.allowed("policy-1"), handlers=build_archival_operation_handlers(config), receipt_store=InMemoryReceiptStore(), version_checker=lambda _request: True, token_validator=lambda _request, _decision: True)


def _owner_result(stage: TransitionStage) -> object:
    receipt = SimpleNamespace(generation=SimpleNamespace(value=7), artifact=SimpleNamespace(owner_native_id=SimpleNamespace(token="raw-1")), receipt_ref=SimpleNamespace(token="receipt-1"), policy_profile=PolicyProfile.RAW_EVIDENCE, stage=stage, liveness=Liveness(LivenessState.ACTIVE, OpaqueReference("test", "evidence")), representation_refs=(SimpleNamespace(opaque_id=SimpleNamespace(token="representation-1")),))
    return SimpleNamespace(transition=SimpleNamespace(stage=stage, liveness=receipt.liveness, receipt=receipt))


def test_operations_dispatch_to_governed_archival_providers(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1", generation=7, representation_id="representation-1"))
    monkeypatch.setattr("app.operations.archival_operations.run_single_record_archive_operation", lambda proof, **kwargs: calls.append(kwargs) or _owner_result(TransitionStage.RETIRED))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    outcome = _kernel(config).execute(_request(ARCHIVE_OPERATION_ID), _delegation(ARCHIVE_OPERATION_ID))
    assert outcome.status is OperationStatus.SUCCEEDED
    assert len(calls) == 1
    assert calls[0]["archive_volume"] is heimdal_cold_volume
    assert calls[0] == {
        "config_root": config.config_root, "channel": "dev", "vault_root": config.vault_root,
        "request_id": "request-1", "archive_volume": heimdal_cold_volume, "effect_check": None,
    }


def test_archival_outcomes_preserve_liveness_generation_policy_and_receipts(monkeypatch) -> None:
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1", generation=7, representation_id="representation-1"))
    monkeypatch.setattr("app.operations.archival_operations.run_single_record_restore_operation", lambda proof, **kwargs: _owner_result(TransitionStage.RESTORED))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    outcome = _kernel(config).execute(_request(RESTORE_OPERATION_ID), _delegation(RESTORE_OPERATION_ID))
    assert outcome.status is OperationStatus.SUCCEEDED
    assert outcome.receipt is not None
    assert outcome.receipt.payload["effect_id"] == "receipt-1"
    assert outcome.receipt.payload["effect_receipt_ref"] == "receipt-1"
    assert outcome.receipt.extensions["archival"] == {
        "artifact_ref": "raw-1",
        "receipt_ref": "receipt-1",
        "generation": 7,
        "artifact_class": "source",
        "policy": "raw_evidence",
        "stage": "restored",
        "liveness": "active",
        "recovery_ref": None,
    }


def test_archival_failures_are_typed_and_recoverable(monkeypatch) -> None:
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    kernel = _kernel(config)
    assert kernel.execute(_request(ARCHIVE_OPERATION_ID, request_id="human", artifact_class=ArtifactClass.HUMAN), _delegation(ARCHIVE_OPERATION_ID)).status is OperationStatus.NOT_SUPPORTED
    assert kernel.execute(_request(ARCHIVE_OPERATION_ID, request_id="derived", artifact_class=ArtifactClass.DERIVED), _delegation(ARCHIVE_OPERATION_ID)).status is OperationStatus.NOT_SUPPORTED
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1", generation=7, representation_id="representation-1"))
    assert kernel.execute(_request(ARCHIVE_OPERATION_ID, request_id="stale", version=6), _delegation(ARCHIVE_OPERATION_ID)).status is OperationStatus.CONFLICTED
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: (_ for _ in ()).throw(RuntimeError()))
    assert kernel.execute(_request(ARCHIVE_OPERATION_ID, request_id="unknown"), _delegation(ARCHIVE_OPERATION_ID)).status is OperationStatus.RECOVERY_REQUIRED


@pytest.mark.parametrize("metadata_case", ["missing", "invalid"])
def test_metadata_refusal_is_rejected_before_archive_effects(
    monkeypatch, tmp_path: Path, metadata_case: str
) -> None:
    config_root = tmp_path / "config"
    config_root.mkdir()
    monkeypatch.delenv("HEIMDAL_ARCHIVE_METADATA_FILE", raising=False)
    if metadata_case == "invalid":
        metadata_path = tmp_path / "archive-metadata.json"
        metadata_path.write_text("{}\n", encoding="utf-8")
        metadata_path.chmod(0o600)
        config_path = config_root / ".env.dev.local"
        config_path.write_text(
            f"HEIMDAL_ARCHIVE_METADATA_FILE={metadata_path}\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(
        "app.operations.archival_operations.resolve_operation_restore_target",
        lambda raw_ref, *, service_reader: SimpleNamespace(
            raw_ref=raw_ref,
            artifact_id="raw-1",
            generation=7,
            representation_id="representation-1",
        ),
    )
    monkeypatch.setattr(local_archive.raw_store, "archive_relocation_lease", lambda: nullcontext())
    monkeypatch.setattr(local_archive.raw_read_gate, "revalidate_operation_target", lambda current, **_: current)
    monkeypatch.setattr(
        local_archive.raw_store,
        "resolve_active_raw_record",
        lambda _record_id: SimpleNamespace(id="raw-1"),
    )
    monkeypatch.setattr(
        local_archive.raw_store,
        "all_raw_representations",
        lambda _record_id: [SimpleNamespace(active=True, id="representation-1", raw_generation=7)],
    )
    monkeypatch.setattr(
        local_archive,
        "relocate_raw_record",
        lambda *args, **kwargs: pytest.fail("archive relocation started before metadata refusal"),
    )

    config = ArchivalOperationServerConfig(config_root, "dev", tmp_path / "vault", archive_volume=heimdal_cold_volume)
    outcome = _kernel(config).execute(
        _request(ARCHIVE_OPERATION_ID, request_id=f"metadata-{metadata_case}"),
        _delegation(ARCHIVE_OPERATION_ID),
    )

    assert outcome.status is OperationStatus.REJECTED
    assert outcome.warnings == ("archive_volume_refused",)
    assert outcome.receipt is not None
    assert outcome.receipt.payload["recovery"] is None
    assert str(config_root) not in repr(outcome)


def test_operation_target_proof_has_only_safe_metadata() -> None:
    assert {field.name for field in fields(OperationTargetProof)} == {"raw_ref", "artifact_id", "generation", "representation_id", "liveness"}
    proof = OperationTargetProof("raw-ref-raw-1", "raw-1", 7, "representation-1", "active")
    assert all(not isinstance(value, (Path, bytes, bytearray, dict)) for value in vars(proof).values())


def test_delegation_for_another_raw_ref_rejects_before_resolution(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: calls.append(raw_ref))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    delegation = _delegation(ARCHIVE_OPERATION_ID)
    delegation["target_ids"] = ["raw-ref-other"]
    assert _kernel(config).execute(_request(ARCHIVE_OPERATION_ID, request_id="other"), delegation).status is OperationStatus.REJECTED
    assert calls == []


def test_substituted_owner_proof_never_reaches_an_owner_effect(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref="raw-ref-other", artifact_id="raw-other", generation=7, representation_id="representation-1"))
    monkeypatch.setattr("app.operations.archival_operations.run_single_record_archive_operation", lambda proof, **kwargs: calls.append("effect"))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    assert _kernel(config).execute(_request(ARCHIVE_OPERATION_ID, request_id="substitution"), _delegation(ARCHIVE_OPERATION_ID)).status is OperationStatus.CONFLICTED
    assert calls == []


def test_definite_pre_effect_retention_refusal_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1", generation=7, representation_id="representation-1"))
    monkeypatch.setattr("app.operations.archival_operations.run_single_record_archive_operation", lambda proof, **kwargs: (_ for _ in ()).throw(ArchiveDegradedError("record_outside_archive_window")))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    outcome = _kernel(config).execute(_request(ARCHIVE_OPERATION_ID, request_id="retention"), _delegation(ARCHIVE_OPERATION_ID))
    assert outcome.status is OperationStatus.REJECTED
    assert outcome.warnings == ("record_outside_archive_window",)
    assert outcome.receipt is not None and outcome.receipt.payload["recovery"] is None


def test_pre_effect_provider_refusals_are_rejected_without_recovery(monkeypatch) -> None:
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target", lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1", generation=7, representation_id="representation-1"))
    config = ArchivalOperationServerConfig(Path("/config"), "dev", Path("/vault"), archive_volume=heimdal_cold_volume)
    monkeypatch.setattr("app.operations.archival_operations.run_single_record_archive_operation", lambda proof, **kwargs: (_ for _ in ()).throw(ArchiveVolumeRefusedError()))
    archive_outcome = _kernel(config).execute(_request(ARCHIVE_OPERATION_ID, request_id="volume"), _delegation(ARCHIVE_OPERATION_ID))
    assert archive_outcome.status is OperationStatus.REJECTED
    assert archive_outcome.warnings == ("archive_volume_refused",)
    assert archive_outcome.receipt is not None and archive_outcome.receipt.payload["recovery"] is None

    monkeypatch.setattr("app.operations.archival_operations.run_single_record_restore_operation", lambda proof, **kwargs: (_ for _ in ()).throw(RetentionWindowMissingError("redacted")))
    restore_outcome = _kernel(config).execute(_request(RESTORE_OPERATION_ID, request_id="window"), _delegation(RESTORE_OPERATION_ID))
    assert restore_outcome.status is OperationStatus.REJECTED
    assert restore_outcome.warnings == ("retention_window_unavailable",)
    assert restore_outcome.receipt is not None and restore_outcome.receipt.payload["recovery"] is None


def test_restore_forwards_exact_proof_fence_to_owner_read(monkeypatch) -> None:
    proof = OperationTargetProof("raw-ref-raw-1", "raw-1", 7, "representation-1", "active")
    monkeypatch.setattr(local_archive.raw_read_gate, "revalidate_operation_target", lambda current, *, service_reader: current)
    observed: dict[str, object] = {}

    def fake_restore_drill(raw_ref: str, **kwargs: object) -> object:
        observed.update({"raw_ref": raw_ref, **kwargs})
        callback = observed["transition_result_sink"]
        assert callable(callback)
        callback(SimpleNamespace())
        return SimpleNamespace()

    monkeypatch.setattr(local_archive, "run_restore_drill", fake_restore_drill)
    result = local_archive.run_single_record_restore_operation(
        proof,
        service_reader=local_archive.OPERATION_RESTORE_SERVICE,
        request_id="restore-request",
    )
    assert result.transition is not None
    assert observed["expected_raw_generation"] == 7
    assert observed["expected_representation_id"] == "representation-1"


def test_restore_drill_rejects_a_newer_active_generation(monkeypatch) -> None:
    record = SimpleNamespace(id="raw-1", content_identity="content")
    current = SimpleNamespace(id="representation-8", raw_generation=8, active=True)
    monkeypatch.setattr(local_archive.raw_read_gate, "resolve_read_allowlist", lambda: {"reader"})
    monkeypatch.setattr(local_archive.raw_read_gate, "_record_id_from_raw_ref", lambda _raw_ref: "raw-1")
    monkeypatch.setattr(local_archive.raw_store, "resolve_active_raw_record", lambda _record_id: record)
    monkeypatch.setattr(local_archive.raw_store, "all_raw_representations", lambda _record_id: [current])

    with pytest.raises(local_archive.raw_read_gate.RawReadRefusedError, match="generation"):
        local_archive.run_restore_drill(
            "opaque-raw-ref",
            reader="reader",
            expected_raw_generation=7,
            expected_representation_id="representation-7",
        )
