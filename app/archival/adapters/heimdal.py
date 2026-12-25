"""Thin GAF adapter over Heimdal's existing governed raw-media seams.

The adapter owns no persistence.  Raw identity/representations remain in
``raw_store``; archive receipts remain HAR-04 manifests; reads remain behind
``raw_read_gate``; and erasure truth remains HAR-05 tombstones and deletion
receipts.
"""

from __future__ import annotations

import hashlib
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Sequence
from uuid import UUID, uuid4

from app.heimdal.archive_volume import ArchiveVolumePreEffectRefusal
from app.archival.contracts import (
    AccessAuthority,
    ArchivalReceipt,
    ArtifactClass,
    ArtifactDescriptor,
    ArtifactIdentity,
    CleanupProof,
    DerivationClass,
    DoctorFinding,
    DurabilityClass,
    Generation,
    Liveness,
    LivenessState,
    OpaqueReference,
    OperationBinding,
    OperationRecord,
    OwnerAuthority,
    PolicyProfile,
    ProvenanceRef,
    Representation,
    RepresentationRef,
    RepresentationReservation,
    TransitionStage,
    VerificationResult,
)
from app.archival.transition import FaultStage, TransitionConflict, TransitionFailure
from app.heimdal import raw_liveness, raw_read_gate, raw_store
from app.heimdal.raw_store import RawRecord, RawRepresentation

ADAPTER_ID = "heimdal"
_REPRESENTATION_NAMESPACE = "heimdal-representation"
_RAW_ID_NAMESPACE = "heimdal-raw"
_RESTORE_CORRELATION_KEY = "archival_restore_correlation"
_RESTORE_OPERATION_KEY = "archival_restore_operation_id"
_OPERATION_SCHEMA = "heimdal_gaf_operation.v1"
_HAR_ARCHIVE_SCHEMA = "heimdal_archive_receipt.v1"


def _opaque(namespace: str, token: str) -> OpaqueReference:
    return OpaqueReference(namespace, token)


def _representation_ref(representation_id: str) -> RepresentationRef:
    return RepresentationRef(
        ADAPTER_ID,
        _opaque(_REPRESENTATION_NAMESPACE, representation_id),
    )


def _representation_id(reference: RepresentationRef) -> str:
    if reference.adapter != ADAPTER_ID or reference.opaque_id.namespace != _REPRESENTATION_NAMESPACE:
        raise TransitionConflict("representation is not owned by the Heimdal adapter")
    return reference.opaque_id.token


@dataclass(frozen=True)
class _RestoreAttempt:
    operation_id: str
    artifact: ArtifactDescriptor
    authority: AccessAuthority
    representation: RepresentationRef | None = None


def describe_raw_media(record: RawRecord, *, generation: int | None = None) -> ArtifactDescriptor:
    """Map one exact owner-native raw generation without minting archive identity."""

    active = [item for item in raw_store.all_raw_representations(record.id) if item.active]
    resolved_generation = generation if generation is not None else (
        active[0].raw_generation if len(active) == 1 else 0
    )
    chain_digest = hashlib.sha256(
        "\x00".join(record.capture_chain).encode("utf-8")
    ).hexdigest()
    identity = ArtifactIdentity(
        OwnerAuthority.CLASS_ADAPTER,
        _opaque(_RAW_ID_NAMESPACE, record.id),
        owner_namespace=ADAPTER_ID,
    )
    return ArtifactDescriptor(
        identity=identity,
        artifact_class=ArtifactClass.SOURCE,
        derivation=DerivationClass.SOURCE,
        durability=DurabilityClass.DURABLE,
        owner=OwnerAuthority.CLASS_ADAPTER,
        generation=Generation(resolved_generation),
        provenance_refs=(
            ProvenanceRef("content", _opaque("heimdal-content", record.content_identity)),
            ProvenanceRef("raw", _opaque("heimdal-raw-ref", raw_read_gate.raw_ref_for(record))),
            ProvenanceRef("capture", _opaque("heimdal-capture-chain", chain_digest)),
        ),
        policy_profile=PolicyProfile.RAW_EVIDENCE,
    )


class HeimdalRawMediaAdapter:
    """Artifact-scoped projection over HAR-01..05 owner-native authority."""

    def __init__(
        self,
        record: RawRecord,
        *,
        generation: int | None = None,
        archive_action: Callable[
            [str, str, Mapping[str, object], Mapping[str, object] | None], object
        ]
        | None = None,
        operation_reader: Callable[[str], Mapping[str, object] | None] | None = None,
        read_key: bytes | None = None,
        restore_operation_id: str | None = None,
        restore_representation_id: str | None = None,
        effect_check: Callable[[], None] | None = None,
    ) -> None:
        self.record = record
        self.artifact = describe_raw_media(record, generation=generation)
        self._archive_action = archive_action
        self._operation_reader = operation_reader
        self._read_key = read_key
        self._restore_operation_id = restore_operation_id
        self._restore_representation_id = restore_representation_id
        self._effect_check = effect_check
        self._binding: OperationBinding | None = None
        self._archive_result: object | None = None
        self._validated_owner_archive_receipt: object | None = None
        self._fenced_terminal_operation: OperationRecord | None = None
        self._failure_reason: str | None = None
        self._restore_attempt: ContextVar[_RestoreAttempt | None] = ContextVar(
            f"heimdal_restore_attempt_{record.id}", default=None
        )
        self._restored_storage_kind: str | None = None

    @property
    def archive_result(self) -> object | None:
        """Return the owner action's response; durable truth is read separately."""

        return self._archive_result

    @property
    def failure_reason(self) -> str | None:
        return self._failure_reason

    @property
    def restored_storage_kind(self) -> str | None:
        return self._restored_storage_kind

    @property
    def owner_archive_receipt(self) -> object | None:
        """Return only the canonical HAR receipt cached by strict readback."""

        return self._validated_owner_archive_receipt

    @staticmethod
    def ref_for(representation: RawRepresentation | str) -> RepresentationRef:
        representation_id = representation if isinstance(representation, str) else representation.id
        return _representation_ref(representation_id)

    def enumerate(self, artifact: ArtifactIdentity) -> Sequence[Representation]:
        if artifact != self.artifact.identity:
            return ()
        rows = raw_store.all_raw_representations(self.record.id)
        if rows:
            return tuple(self._project(row) for row in rows)
        tombstone = self._tombstone()
        if tombstone is None:
            return ()
        cleanup = self.read_cleanup(self.artifact)
        terminal = cleanup is not None
        terminal_ref = _representation_ref(f"erased-generation-{tombstone.generation}")
        return (
            Representation(
                artifact,
                terminal_ref,
                Generation(tombstone.generation),
                TransitionStage.ERASED if terminal else TransitionStage.ERASE_PENDING,
                Liveness(
                    LivenessState.ERASED if terminal else LivenessState.ERASURE_PENDING,
                    _opaque("heimdal-deletion", tombstone.deletion_receipt_id),
                ),
            ),
        )

    def resolve(self, reference: RepresentationRef) -> Representation:
        representation_id = _representation_id(reference)
        for row in raw_store.all_raw_representations(self.record.id):
            if row.id == representation_id:
                return self._project(row)
        tombstone = self._tombstone()
        if tombstone is not None and representation_id == f"erased-generation-{tombstone.generation}":
            return self.enumerate(self.artifact.identity)[0]
        raise TransitionFailure(FaultStage.READBACK, "representation readback is unavailable")

    def authorize_read(
        self, artifact: ArtifactDescriptor, authority: AccessAuthority
    ) -> ArchivalReceipt:
        self._require_artifact(artifact)
        if authority.issuer is not OwnerAuthority.CLASS_ADAPTER or authority.grant_ref.namespace != "heimdal-reader":
            raise TransitionConflict("restore authority is not Heimdal reader authority")
        if authority.grant_ref.token not in raw_read_gate.resolve_read_allowlist():
            raise raw_read_gate.RawReadRefusedError(
                f"reader {authority.grant_ref.token!r} is not permitted to read raw evidence"
            )
        active = [item for item in raw_store.all_raw_representations(self.record.id) if item.active]
        if len(active) != 1:
            raise TransitionFailure(FaultStage.AUTHORIZATION, "active raw representation unavailable")
        if (
            self._restore_representation_id is not None
            and active[0].id != self._restore_representation_id
        ):
            raise raw_read_gate.RawReadRefusedError(
                "restore representation changed before owner read"
            )
        if active[0].raw_generation != artifact.generation.value:
            raise raw_read_gate.RawReadRefusedError(
                "restore generation changed before owner read"
            )
        representation = self.ref_for(active[0])
        attempt = _RestoreAttempt(self._restore_operation_id or str(uuid4()), artifact, authority, representation)
        self._restore_attempt.set(attempt)
        return self._receipt(
            stage=TransitionStage.ACTIVE,
            refs=(representation,),
            receipt_id=f"read-gate-{attempt.operation_id}",
        )

    def bind_operation(self, binding: OperationBinding) -> OperationRecord:
        if binding.artifact != self.artifact.identity or binding.generation != self.artifact.generation:
            raise TransitionConflict("archive binding differs from exact Heimdal generation")
        self._binding = binding
        owner_manifest = self._read_manifest(binding)
        loaded = self.read_operation(binding.idempotency_key)
        if self._archive_action is None:
            raise TransitionFailure(FaultStage.BINDING, "archive owner action unavailable")
        try:
            receipt_digest = hashlib.sha256(binding.idempotency_key.encode("utf-8")).hexdigest()
            receipt_id = (
                str(owner_manifest["receipt_id"])
                if owner_manifest is not None
                else str(UUID(receipt_digest[:32]))
            )
            self._archive_result = self._archive_action(
                _representation_id(binding.target),
                receipt_id,
                self._binding_payload(binding),
                owner_manifest,
            )
        except ArchiveVolumePreEffectRefusal:
            # The owner has proved no relocation effect has started.
            raise
        except Exception as exc:
            reason = getattr(exc, "reason", "archive_relocation_failed")
            self._failure_reason = str(reason)
            raise TransitionFailure(FaultStage.BINDING_AFTER_EFFECT, str(reason)) from exc
        if loaded is not None and loaded.completed:
            owner_receipt = getattr(self._archive_result, "receipt", None)
            owner_receipt_id = getattr(owner_receipt, "receipt_id", None)
            if (
                loaded.receipt is None
                or owner_receipt_id != loaded.receipt.receipt_ref.token
            ):
                raise TransitionConflict(
                    "fenced owner receipt differs from terminal operation readback"
                )
            self._validated_owner_archive_receipt = owner_receipt
            self._fenced_terminal_operation = loaded
            return loaded
        loaded = self.read_operation(binding.idempotency_key)
        if loaded is None:
            raise TransitionFailure(FaultStage.READBACK, "archive owner receipt unavailable")
        return loaded

    def read_operation(self, idempotency_key: str) -> OperationRecord | None:
        binding = self._binding
        if binding is None or binding.idempotency_key != idempotency_key:
            return None
        if self._failure_reason is not None:
            raise TransitionFailure(FaultStage.READBACK, self._failure_reason)
        if (
            self._fenced_terminal_operation is not None
            and self._fenced_terminal_operation.binding == binding
        ):
            return self._fenced_terminal_operation
        self._validated_owner_archive_receipt = None
        manifest = self._read_manifest(binding)
        legacy_manifest = manifest is not None and "gaf_operation" not in manifest
        if manifest is not None and not legacy_manifest:
            self._validate_operation_binding(binding, manifest)
        target_id = _representation_id(binding.target)
        rows = raw_store.all_raw_representations(self.record.id)
        target = next((row for row in rows if row.id == target_id), None)
        source = next((row for row in rows if row.id == _representation_id(binding.source)), None)
        if manifest is not None:
            if source is None:
                lineage = "legacy" if legacy_manifest else "current"
                raise TransitionConflict(
                    f"{lineage} HAR manifest has no registered source"
                )
            self._validate_owner_manifest(
                binding,
                source,
                target,
                manifest,
                legacy=legacy_manifest,
            )
            if manifest.get("ownership_state") == "verified":
                from app.heimdal.local_archive import _archive_receipt_from_manifest

                self._validated_owner_archive_receipt = _archive_receipt_from_manifest(
                    manifest
                )
        if target is None:
            return OperationRecord(binding)
        reservation = RepresentationReservation(
            binding.artifact,
            binding.target,
            binding.generation,
            _opaque("heimdal-reservation", target.id),
        )
        # A valid pre-GAF manifest is owner retry evidence, not a durable GAF
        # completion. The owner action resumes it and writes the immutable GAF
        # tuple before any new effect; only that upgraded manifest can complete
        # the common operation.
        verified = bool(
            manifest is not None
            and not legacy_manifest
            and manifest.get("ownership_state") == "verified"
        )
        completed = bool(verified and target.active and source is not None and not source.active)
        if not verified:
            return OperationRecord(binding, reservation=reservation)
        verification = VerificationResult(
            binding.target,
            binding.generation,
            True,
            _opaque("heimdal-archive-verification", target.id),
        )
        receipt_id = str(manifest.get("receipt_id", "")) if manifest is not None else ""
        if not receipt_id:
            raise TransitionFailure(FaultStage.READBACK, "HAR archive receipt id is unavailable")
        return OperationRecord(
            binding,
            reservation=reservation,
            copied=True,
            verification=verification,
            receipt=self._receipt(
                stage=TransitionStage.RETIRED if completed else TransitionStage.VERIFIED,
                refs=(binding.source, binding.target),
                receipt_id=receipt_id,
            ),
            activated=target.active,
            retired=bool(source is not None and not source.active),
            completed=completed,
        )

    def reserve(self, binding: OperationBinding) -> RepresentationReservation:
        raise TransitionFailure(FaultStage.RESERVATION, "owner archive transition is atomic")

    def copy(self, binding: OperationBinding, reservation: RepresentationReservation) -> None:
        raise TransitionFailure(FaultStage.BYTES, "owner archive transition is atomic")

    def verify(self, binding: OperationBinding, reservation: RepresentationReservation) -> VerificationResult:
        raise TransitionFailure(FaultStage.VERIFICATION, "owner archive transition is atomic")

    def durable_receipt(
        self,
        binding: OperationBinding,
        reservation: RepresentationReservation,
        verification: VerificationResult,
    ) -> ArchivalReceipt:
        raise TransitionFailure(FaultStage.RECEIPT, "owner archive transition is atomic")

    def activate(
        self,
        binding: OperationBinding,
        reservation: RepresentationReservation,
        verification: VerificationResult,
        receipt: ArchivalReceipt,
    ) -> None:
        raise TransitionFailure(FaultStage.ACTIVATION, "owner archive transition is atomic")

    def retire(self, binding: OperationBinding, representation: Representation, receipt: ArchivalReceipt) -> None:
        raise TransitionFailure(FaultStage.RETIREMENT, "owner archive transition is atomic")

    def complete_operation(self, binding: OperationBinding, receipt: ArchivalReceipt) -> ArchivalReceipt:
        raise TransitionFailure(FaultStage.COMPLETION, "owner archive transition is atomic")

    def restore(
        self,
        artifact: ArtifactDescriptor,
        authority: AccessAuthority,
        representation: RepresentationRef,
    ) -> ArchivalReceipt:
        self._require_artifact(artifact)
        attempt = self._restore_attempt.get()
        if (
            attempt is None
            or attempt.artifact != artifact
            or authority != attempt.authority
        ):
            raise TransitionConflict("restore authority differs from the authorized gate")
        if attempt.representation != representation:
            raise TransitionConflict(
                "restore representation differs from the authorized gate"
            )
        correlation = self._restore_correlation(
            artifact, representation, authority, attempt.operation_id
        )
        restored = raw_read_gate.read_raw_record(
            raw_read_gate.raw_ref_for(self.record),
            reader=authority.grant_ref.token,
            purpose="heimdal_archive_restore_drill",
            key=self._read_key,
            expected_representation_id=_representation_id(representation),
            expected_raw_generation=artifact.generation.value,
            payload={
                _RESTORE_OPERATION_KEY: attempt.operation_id,
                _RESTORE_CORRELATION_KEY: correlation,
                "archival_generation": artifact.generation.value,
                "archival_representation_id": _representation_id(representation),
            },
            **({"effect_check": self._effect_check} if self._effect_check is not None else {}),
        )
        self._restored_storage_kind = restored.storage_kind
        if restored.representation_id != _representation_id(representation):
            raise TransitionConflict("restore readback selected a different representation")
        if raw_store.compute_raw_content_identity(restored.plaintext) != self.record.content_identity:
            raise TransitionConflict("restore identity differs from owner-native identity")
        return self._receipt(
            stage=TransitionStage.RESTORED,
            refs=(representation,),
            receipt_id=restored.receipt.id,
        )

    def read_restore(
        self, artifact: ArtifactDescriptor, representation: RepresentationRef
    ) -> ArchivalReceipt | None:
        self._require_artifact(artifact)
        attempt = self._restore_attempt.get()
        if (
            attempt is None
            or attempt.artifact != artifact
            or attempt.representation != representation
        ):
            return None
        authority = attempt.authority
        correlation = self._restore_correlation(
            artifact, representation, authority, attempt.operation_id
        )
        matches = [
            receipt
            for receipt in raw_read_gate.all_raw_read_receipts()
            if receipt.raw_ref == raw_read_gate.raw_ref_for(self.record)
            and receipt.purpose == "heimdal_archive_restore_drill"
            and receipt.reader == authority.grant_ref.token
            and receipt.payload.get(_RESTORE_OPERATION_KEY) == attempt.operation_id
            and receipt.payload.get(_RESTORE_CORRELATION_KEY) == correlation
            and receipt.content_identity == self.record.content_identity
            and type(receipt.payload.get("archival_generation")) is int
            and receipt.payload.get("archival_generation")
            == artifact.generation.value
            and receipt.payload.get("archival_representation_id")
            == _representation_id(representation)
            and receipt.payload.get(
                raw_read_gate.ACTUAL_REPRESENTATION_ID_PAYLOAD_KEY
            )
            == _representation_id(representation)
            and type(
                receipt.payload.get(raw_read_gate.ACTUAL_RAW_GENERATION_PAYLOAD_KEY)
            )
            is int
            and receipt.payload.get(raw_read_gate.ACTUAL_RAW_GENERATION_PAYLOAD_KEY)
            == artifact.generation.value
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise TransitionConflict("restore operation has ambiguous owner receipts")
        return self._receipt(
            stage=TransitionStage.RESTORED,
            refs=(representation,),
            receipt_id=matches[0].id,
        )

    def cleanup(self, artifact: ArtifactDescriptor) -> CleanupProof:
        proof = self.read_cleanup(artifact)
        if proof is None:
            raise TransitionFailure(FaultStage.CLEANUP, "HAR-05 all-copy cleanup remains pending")
        return proof

    def read_cleanup(self, artifact: ArtifactDescriptor) -> CleanupProof | None:
        self._require_artifact(artifact)
        tombstone = self._tombstone()
        if tombstone is None or tombstone.generation != artifact.generation.value:
            return None
        receipt = next(
            (item for item in raw_liveness.all_deletion_receipts() if item.id == tombstone.deletion_receipt_id),
            None,
        )
        if (
            receipt is None
            or not receipt.receipted
            or receipt.record_id != self.record.id
            or receipt.record_id != tombstone.record_id
            or receipt.content_identity != self.record.content_identity
            or receipt.content_identity != tombstone.content_identity
            or receipt.reason != tombstone.reason
            or receipt.deleted_at != tombstone.erased_at
            or tombstone.raw_ref != raw_read_gate.raw_ref_for(self.record)
            or raw_store.all_raw_representations(self.record.id)
        ):
            return None
        if "cold_cleanup_location_refs" not in receipt.payload:
            return None
        cleanup_refs = receipt.payload["cold_cleanup_location_refs"]
        if not isinstance(cleanup_refs, list) or cleanup_refs:
            return None
        return CleanupProof(
            artifact.identity,
            artifact.generation,
            artifact.policy_profile,
            (_representation_ref(f"erased-generation-{tombstone.generation}"),),
            True,
            _opaque("heimdal-deletion", receipt.id),
        )

    def doctor(self) -> Sequence[DoctorFinding]:
        return ()

    @staticmethod
    def _binding_payload(binding: OperationBinding) -> dict[str, object]:
        return {
            "schema": _OPERATION_SCHEMA,
            "idempotency_key": binding.idempotency_key,
            "artifact_id": binding.artifact.owner_native_id.token,
            "generation": binding.generation.value,
            "policy": binding.policy.value,
            "source_representation_id": _representation_id(binding.source),
            "target_representation_id": _representation_id(binding.target),
        }

    @classmethod
    def _validate_operation_binding(
        cls, binding: OperationBinding, manifest: Mapping[str, object]
    ) -> None:
        expected = cls._binding_payload(binding)
        actual = manifest.get("gaf_operation")
        if not isinstance(actual, dict) or set(actual) != set(expected):
            raise TransitionConflict("durable Heimdal operation binding differs")
        if any(
            type(actual[field]) is not type(value) or actual[field] != value
            for field, value in expected.items()
        ):
            raise TransitionConflict("durable Heimdal operation binding differs")

    def _read_manifest(self, binding: OperationBinding) -> Mapping[str, object] | None:
        if self._operation_reader is None:
            return None
        return self._operation_reader(_representation_id(binding.target))

    def _validate_owner_manifest(
        self,
        binding: OperationBinding,
        source: RawRepresentation,
        target: RawRepresentation | None,
        manifest: Mapping[str, object],
        *,
        legacy: bool,
    ) -> None:
        lineage = "legacy" if legacy else "current"
        if source.raw_generation != binding.generation.value or (
            target is not None and target.raw_generation != binding.generation.value
        ):
            raise TransitionConflict(
                f"{lineage} HAR registered generation differs"
            )
        expected = {
            "record_id": self.record.id,
            "content_identity": self.record.content_identity,
            "representation_id": _representation_id(binding.target),
            "raw_generation": binding.generation.value,
        }
        if target is not None:
            expected.update(
                {
                    "location_ref": target.location_ref,
                    "archive_token": target.archive_token,
                    "archive_generation": target.archive_generation,
                }
            )
        else:
            for field in ("location_ref", "archive_token", "archive_generation"):
                if not isinstance(manifest.get(field), str) or not manifest.get(field):
                    raise TransitionConflict(f"{lineage} HAR manifest binding differs")
        ownership_state = manifest.get("ownership_state")
        if type(ownership_state) is not str or ownership_state not in {
            "reserved",
            "verified",
        } or any(
            type(manifest.get(field)) is not type(value)
            or manifest.get(field) != value
            for field, value in expected.items()
        ):
            raise TransitionConflict(f"{lineage} HAR manifest binding differs")
        if target is None:
            if legacy or ownership_state != "reserved" or not source.active:
                raise TransitionConflict(f"{lineage} HAR manifest state differs")
        elif source.active == target.active:
            raise TransitionConflict(f"{lineage} HAR manifest activation state differs")
        receipt_id = manifest.get("receipt_id")
        ciphertext_hash = hashlib.sha256(source.ciphertext).hexdigest()
        verified_at = manifest.get("verified_at")
        if type(receipt_id) is not str or type(verified_at) is not str:
            raise TransitionConflict(f"{lineage} HAR receipt fields are invalid")
        try:
            canonical_receipt_id = str(UUID(str(receipt_id)))
            parsed_verified_at = datetime.fromisoformat(
                str(verified_at).replace("Z", "+00:00")
            )
        except (TypeError, ValueError, AttributeError) as exc:
            raise TransitionConflict(f"{lineage} HAR receipt fields are invalid") from exc
        if (
            manifest.get("schema") != _HAR_ARCHIVE_SCHEMA
            or canonical_receipt_id != receipt_id
            or type(manifest.get("encrypted_bytes")) is not int
            or manifest.get("encrypted_bytes") != len(source.ciphertext)
            or type(manifest.get("ciphertext_sha256")) is not str
            or manifest.get("ciphertext_sha256") != ciphertext_hash
            or parsed_verified_at.tzinfo is None
        ):
            raise TransitionConflict(f"{lineage} HAR receipt fields differ")
        if target is not None and ownership_state == "verified":
            try:
                target_ciphertext = raw_store._representation_ciphertext(target)  # noqa: SLF001
                raw_store.decrypt_and_verify_raw_bytes(
                    self.record.content_identity,
                    target_ciphertext,
                    target.nonce,
                    key=self._read_key or raw_store.resolve_raw_store_key(),
                )
            except (
                raw_store.RawRepresentationUnavailableError,
                raw_store.RawRepresentationIdentityMismatchError,
                OSError,
            ) as exc:
                raise TransitionConflict(
                    f"{lineage} HAR target ciphertext is unavailable"
                ) from exc
            if (
                len(target_ciphertext) != manifest.get("encrypted_bytes")
                or hashlib.sha256(target_ciphertext).hexdigest()
                != manifest.get("ciphertext_sha256")
            ):
                raise TransitionConflict(
                    f"{lineage} HAR target ciphertext differs"
                )

    def _restore_correlation(
        self,
        artifact: ArtifactDescriptor,
        representation: RepresentationRef,
        authority: AccessAuthority,
        operation_id: str,
    ) -> str:
        return hashlib.sha256(
            (
                f"{self.record.id}:{artifact.generation.value}:"
                f"{_representation_id(representation)}:{authority.grant_ref.token}:"
                f"{operation_id}"
            ).encode()
        ).hexdigest()

    def _project(self, row: RawRepresentation) -> Representation:
        stage = TransitionStage.ACTIVE if row.active else TransitionStage.RETIRED
        state = LivenessState.ACTIVE if row.active else LivenessState.STALE
        return Representation(
            self.artifact.identity,
            self.ref_for(row),
            Generation(row.raw_generation),
            stage,
            Liveness(state, _opaque("heimdal-raw-state", row.id)),
        )

    def _receipt(
        self,
        *,
        stage: TransitionStage,
        refs: tuple[RepresentationRef, ...],
        receipt_id: str,
    ) -> ArchivalReceipt:
        return ArchivalReceipt(
            _opaque("heimdal-archival-receipt", receipt_id),
            self.artifact.identity,
            self.artifact.generation,
            stage,
            self.artifact.policy_profile,
            Liveness(LivenessState.ACTIVE, _opaque("heimdal-raw-state", receipt_id)),
            self.artifact.provenance_refs,
            refs,
        )

    def _tombstone(self) -> raw_liveness.RawDeletionTombstone | None:
        return next(
            (item for item in raw_liveness.all_deletion_tombstones() if item.record_id == self.record.id),
            None,
        )

    def _require_artifact(self, artifact: ArtifactDescriptor) -> None:
        if artifact != self.artifact:
            raise TransitionConflict("artifact differs from exact Heimdal identity/generation")


__all__ = ["ADAPTER_ID", "HeimdalRawMediaAdapter", "describe_raw_media"]
