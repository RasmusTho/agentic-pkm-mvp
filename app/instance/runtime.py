from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping
from uuid import uuid4

import yaml

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.instance.background_authority import (
        BackgroundIntentAdminService,
        BackgroundRuntimeRoleStore,
    )
    from app.instance.vault_dimensions import VaultDimensionService

from app.instance import channel_transfer as _channel_transfer
from app.instance.filesystem_identity import (
    FilesystemIdentityError,
    resolve_filesystem_root_identity,
    same_filesystem_root,
)
from app.instance.instance_state import (
    DeploymentQuiescenceProof,
    InstanceStateBackup,
    InstanceStateLayout,
    InstanceStatePreflightError,
    LegacyRegistryFinalExport,
    preflight_instance_state,
    validate_registry_disjoint_from_content,
)
from app.instance.ownership_ledger import (
    LEGACY_LEDGER_SCHEMA,
    LegacyOwner,
    LedgerError,
    LedgerSnapshot,
    OwnershipLedger,
)
from app.instance.scalar_rollback_guard import (
    ScalarRollbackGuardReceipt,
    preflight_scalar_rollback_guard,
)
from app.instance.default_vault import (
    InstanceDefaultVaultService,
    VaultSelectionError,
)
from app.instance.local_operator_principal import (
    MINIMUM_RUNTIME_PRINCIPAL_KEY,
    LocalOperatorPrincipalStore,
    PRINCIPAL_RECORD_FILENAME,
    PrincipalPreflightError,
)
from app.instance.settings_rebind import (
    MINIMUM_SETTINGS_REBIND_RUNTIME,
    MINIMUM_SETTINGS_REBIND_RUNTIME_KEY,
    SettingsRebindStore,
)
from app.instance.vault_registry import (
    AppLocalSettings,
    AppLocalSettingsStore,
    CapabilityNotReadyError,
    DEFAULT_PROVENANCE_FIRST_INITIALIZE,
    DEFAULT_PROVENANCE_FIRST_OPEN_EXISTING,
    RegistryDefaultConflict,
    RegistryError,
    RegistryRevisionConflict,
    RegistryActivationProof,
    RegistrySnapshot,
    REGISTRY_AUTHORITY_ACTIVE,
    RemovalTombstone,
    TransferLineage,
    VaultRegistration,
    VaultRegistryStore,
)


@dataclass(frozen=True)
class BindingLifecycleOperations:
    """Explicit execution effects needed by binding rebuild and transfer consumers."""

    scan_markdown_files: Callable[[Path], Mapping[str, float]]
    ingest_changed_payload: Callable[..., dict[str, object]]
    drain_outbox: Callable[..., Mapping[str, Any]]
    rebuild_episodes_projection: Callable[..., object]
    rebuild_standing_questions_projection: Callable[..., object]
    questions_directory_missing_error: type[FileNotFoundError]


def _require_binding_lifecycle_operations(
    operations: BindingLifecycleOperations | None,
) -> BindingLifecycleOperations:
    if operations is None:
        raise CapabilityNotReadyError(
            "binding lifecycle scan, payload and drain operations are not configured"
        )
    return operations


@contextmanager
def _producer_transition_locked(layout: InstanceStateLayout) -> Iterator[None]:
    """Serialize registry producer transitions and deployment finalization."""

    lock_path = layout.root / "bootstrap.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "a+b", closefd=True) as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


#: Bound on the deployment-begin admission wait (#6733). Most holders (scalar admission, quiescence
#: proof, release) hold the lock for seconds; background authority cutover and similar in-deploy
#: steps can take minutes. An unbounded wait once left a DEV deploy pending for about 25 h.
#: Contention past this bound refuses instead, and the ordinary deploy failure path runs.
DEPLOYMENT_BEGIN_ADMISSION_TIMEOUT_S = 600.0
_DEPLOYMENT_ADMISSION_POLL_S = 0.25


class DeploymentAdmissionBusyError(InstanceStatePreflightError):
    """The deployment admission lock stayed held past the bounded wait; nothing was installed."""


@contextmanager
def _deployment_admission_locked(
    host_global_root: Path, *, timeout_s: float | None = None
) -> Iterator[None]:
    """Serialize deployment-begin with scalar rollback admission.

    ``timeout_s=None`` waits as long as the holder keeps the lock. With a bound, the exclusive lock
    is polled until the deadline and contention raises :class:`DeploymentAdmissionBusyError`
    before anything runs under the lock; the caller never proceeds without it (#6733).
    """

    lock_path = Path(host_global_root) / "deployment-admission.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "a+b", closefd=True) as handle:
        if timeout_s is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DeploymentAdmissionBusyError(
                            "deployment admission is busy"
                        ) from None
                    time.sleep(min(_DEPLOYMENT_ADMISSION_POLL_S, remaining))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class InstanceRegistryRuntime:
    """Instance-owned registry lifecycle and channel-transfer authority seam."""

    def __init__(
        self,
        layout: InstanceStateLayout,
        ledger: OwnershipLedger,
        *,
        legacy_path: Path | None = None,
        binding_lifecycle_operations: BindingLifecycleOperations | None = None,
        initialize_layout: bool = True,
    ) -> None:
        self.layout = layout
        if initialize_layout:
            self.layout.ensure()
        else:
            self.layout.require_existing()
        self.registry = VaultRegistryStore(layout.registry_path)
        self.ledger = ledger
        self._legacy_path = legacy_path or (layout.root / "legacy-app-local.md")
        self.binding_lifecycle_operations = binding_lifecycle_operations
        #: Headless removal/reactivation states its watcher posture explicitly (MVR-06B).
        self.lifecycle_watcher_posture: dict[str, Any] | None = None

    @classmethod
    def for_paths(
        cls,
        layout: InstanceStateLayout,
        host_global_root: Path,
        *,
        binding_lifecycle_operations: BindingLifecycleOperations | None = None,
        initialize_layout: bool = True,
    ) -> InstanceRegistryRuntime:
        return cls(
            layout,
            OwnershipLedger(Path(host_global_root).resolve(strict=False)),
            binding_lifecycle_operations=binding_lifecycle_operations,
            initialize_layout=initialize_layout,
        )

    def require_binding_lifecycle_operations(self) -> BindingLifecycleOperations:
        return _require_binding_lifecycle_operations(self.binding_lifecycle_operations)

    def open_settings_rebind_store(self) -> SettingsRebindStore:
        """Open the dormant record only after this image passes its floor."""

        _require_runtime_floor(self.registry.load(), scalar_runtime=False)
        return SettingsRebindStore(self.registry)

    def bootstrap_env_binding(
        self,
        *,
        vault_root: Path,
        watcher_vault_path: Path,
        legacy_owner_receipt_path: Path | None = None,
    ) -> VaultRegistration:
        self._require_established_ownership(self.registry.load())
        with self._bootstrap_locked():
            return self._bootstrap_env_binding_locked(
                vault_root=vault_root,
                watcher_vault_path=watcher_vault_path,
                legacy_owner_receipt_path=legacy_owner_receipt_path,
            )

    def _bootstrap_env_binding_locked(
        self,
        *,
        vault_root: Path,
        watcher_vault_path: Path,
        legacy_owner_receipt_path: Path | None = None,
    ) -> VaultRegistration:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        root_identity = resolve_filesystem_root_identity(vault_root)
        watcher_identity = resolve_filesystem_root_identity(watcher_vault_path)
        if not same_filesystem_root(root_identity, watcher_identity):
            raise RegistryError("conflicting bootstrap roots")
        current = self.registry.load()
        self._require_established_ownership(current)
        validate_registry_disjoint_from_content(
            self.layout.registry_path,
            [Path(root_identity.canonical_path)]
            + [Path(item.path) for item in current.registrations.values()],
        )
        for registration in current.registrations.values():
            if same_filesystem_root(
                resolve_filesystem_root_identity(registration.path), root_identity
            ):
                try:
                    self.ledger.recover_or_require_active(
                        registration.vault_binding_id,
                        channel_id=self.layout.channel_id,
                        root=Path(root_identity.canonical_path),
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
                except LedgerError:
                    # The selected root can have a different canonical path
                    # in a container while its filesystem identity belongs to
                    # the host namespace that established the registration.
                    # In that remount shape, direct HMAC identity admission is
                    # expected to fail; continue to the receipt-bound branch
                    # below, which re-authenticates the exact registration,
                    # path, binding checkpoint, and host-produced identity.
                    pass
                else:
                    return self._complete_authenticated_legacy_identity_locked(
                        registration, current=current,
                        source_root=Path(root_identity.canonical_path),
                    )
        # A consumer can see the canonical selected-root path through a
        # remount while its local inode is necessarily different from the
        # host identity that established this registration.  That namespace
        # difference is never path-only authority: accept it only through the
        # private, host-produced receipt and the ledger's HMAC identity seam.
        remounted = [
            registration
            for registration in current.registrations.values()
            if same_filesystem_root(
                resolve_filesystem_root_identity(registration.path),
                root_identity,
            )
        ]
        if remounted:
            if len(remounted) != 1 or legacy_owner_receipt_path is None:
                raise RegistryError(
                    "registered remounted root has no authenticated ownership receipt"
                )
            registration = remounted[0]
            owners = _load_legacy_owner_inventory(
                legacy_owner_receipt_path,
                registry=current,
                channel=self.layout.channel_id,
                require_receipt_integrity=True,
                require_explicit_binding=True,
            )
            matching_owners = [
                owner
                for owner in owners
                if owner.channel_id == self.layout.channel_id
                and owner.vault_binding_id == registration.vault_binding_id
                and Path(owner.root).expanduser().resolve(strict=False)
                == Path(registration.path).expanduser().resolve(strict=False)
            ]
            if len(matching_owners) != 1:
                raise RegistryError(
                    "registered remounted root has no authenticated ownership receipt"
                )
            try:
                self.ledger.recover_or_require_active_from_host_receipt(
                    matching_owners[0],
                    channel_id=self.layout.channel_id,
                    persist=False,
                    require_receipt_checkpoint=True,
                    require_active=True,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
            except LedgerError as exc:
                raise RegistryError(
                    "registered remounted root has no authenticated ownership reservation"
                ) from exc
            return self._complete_authenticated_legacy_identity_locked(
                registration, current=current,
                source_root=Path(root_identity.canonical_path),
                host_owner=matching_owners[0],
            )
        for tombstone in current.removal_tombstones.values():
            if same_filesystem_root(
                resolve_filesystem_root_identity(tombstone.path), root_identity
            ):
                raise CapabilityNotReadyError(
                    "MVR-06B consumer drain floor seals tombstone reactivation"
                )
        if current.registrations:
            if current.authority != REGISTRY_AUTHORITY_ACTIVE:
                raise CapabilityNotReadyError("MVR-01C authority cutover seals second registration")
            return self._register_active_locked(
                Path(root_identity.canonical_path),
                producer="bootstrap",
                current=current,
            )
        pending = (
            self.ledger.pending_registration(
                channel_id=self.layout.channel_id,
                root=Path(root_identity.canonical_path),
            )
            if self.ledger.path.is_file() and self.ledger.key_path.is_file()
            else None
        )
        registration = self._new_registration(
            Path(root_identity.canonical_path),
            vault_binding_id=(
                pending.vault_binding_id if pending is not None else None
            ),
        )
        self.ledger.reserve(
            channel_id=self.layout.channel_id,
            vault_binding_id=registration.vault_binding_id,
            root=Path(registration.path),
            allow_same_channel_nested=False,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        try:
            self.registry.register(
                registration,
                expected_revision=current.revision,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
        except Exception:
            # A retry can recover a prepared lease only when the registry commit exists;
            # otherwise leaving it pending is safer than allowing a conflicting owner.
            raise
        self.ledger.activate(
            registration.vault_binding_id,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        return registration

    def _require_established_ownership(self, current: RegistrySnapshot) -> None:
        if current.revision > 0:
            self.ledger.require_existing()

    @contextmanager
    def _bootstrap_locked(self) -> Iterator[None]:
        with _producer_transition_locked(self.layout):
            yield

    @contextmanager
    def first_vault_bootstrap_lock(self) -> Iterator[None]:
        """Serialize bootstrap issuance with the first-vault owner transaction."""

        with self._bootstrap_locked():
            yield

    def prepare_nested_registration(self, child_root: Path) -> VaultRegistration:
        del child_root
        raise CapabilityNotReadyError(
            "MVR-01C authority cutover exposes nested registration only through "
            "the active production picker"
        )

    def production_register(
        self,
        path: Path,
        *,
        producer: str,
        first_default_provenance: str | None = None,
    ) -> VaultRegistration:
        if producer not in {"picker", "api", "cli", "import", "bootstrap", "direct-service"}:
            raise RegistryError("unknown registry producer")
        with self._bootstrap_locked():
            current = self.registry.load()
            if current.authority != REGISTRY_AUTHORITY_ACTIVE:
                raise CapabilityNotReadyError(
                    "MVR-01C authority cutover seals production registration"
                )
            return self._register_active_locked(
                path,
                producer=producer,
                current=current,
                allow_same_channel_nested=producer == "picker",
                first_default_provenance=first_default_provenance,
            )

    def register_first_vault(
        self,
        path: Path,
        *,
        provenance: str,
    ) -> VaultRegistration:
        """MVR-02 first-vault default producer for a fresh no-vault instance.

        A no-vault instance that initializes its first vault, or first opens an
        existing initialized/uninitialized root, records that stable binding as
        its explicit default inside the same locked registration transaction —
        exactly once, and only when that transaction itself proves there were no
        prior registrations and no prior default. A later open, picker change, or
        last-active write never replaces it, and explicitly initializing a
        provisional binding later completes its identity through
        :meth:`complete_initialization` without replacing either the binding or
        this default.

        The env bootstrap adapter deliberately does **not** route here: an env
        `VAULT_ROOT` stays an explicit legacy bootstrap, never a hidden default.

        MVR-05B owns the authenticated request ingress that reaches this producer
        from the picker; MVR-02 owns the transaction and its atomicity.
        """

        if provenance not in {
            DEFAULT_PROVENANCE_FIRST_INITIALIZE,
            DEFAULT_PROVENANCE_FIRST_OPEN_EXISTING,
        }:
            raise RegistryError(f"unsupported first-vault provenance: {provenance}")
        with self._bootstrap_locked():
            current = self.registry.load()
            if current.registrations or current.default_vault_binding_id is not None:
                raise RegistryDefaultConflict(
                    "the first-vault default producer requires an empty registry "
                    "with no explicit default"
                )
            self._require_established_ownership(current)
            return self._register_first_locked(
                path,
                current=current,
                first_default_provenance=provenance,
            )

    def initialize_and_register_first_vault(
        self,
        path: Path,
        *,
        precondition: object,
        initialize: Callable[[], object],
        recover: Callable[[], object],
    ) -> tuple[VaultRegistration, object]:
        """Run the authenticated MVR-05B first-initialize transaction.

        The precondition is revalidated while the producer transition lock is held.  A
        pending ownership lease is durable before the owner-native content effect.  If the
        process dies after that effect, a retry observes the settings identity and finishes
        the existing binding; it never calls a destructive initializer a second time.
        """

        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY
        from app.instance.first_vault_bootstrap import FirstVaultBootstrapError

        with self._bootstrap_locked():
            current = self.registry.load()
            validator = getattr(precondition, "validate_for_runtime", None)
            if validator is None:
                raise FirstVaultBootstrapError("first-vault precondition has no runtime validator")
            record = validator(current, path)
            binding_id = getattr(record, "binding_id", None) or f"binding-{uuid4()}"

            if current.registrations:
                if set(current.registrations) != {binding_id}:
                    raise RegistryDefaultConflict(
                        "first-vault bootstrap found a different registry mutation"
                    )
                registration = current.registrations[binding_id]
                if current.default_vault_binding_id != binding_id:
                    raise RegistryDefaultConflict(
                        "first-vault bootstrap found a default mismatch during recovery"
                    )
                self.ledger.activate(
                    binding_id,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
                result = recover()
                context = getattr(result, "context", None)
                if context is None or not context.is_selected:
                    raise RegistryError(
                        "first-vault recovery returned a non-selected vault context"
                    )
                complete = getattr(precondition, "complete", None)
                if complete is not None:
                    complete(
                        record,
                        vault_id=registration.vault_id or "",
                        local_instance_id=registration.local_instance_id or "",
                    )
                return registration, result

            root_identity = resolve_filesystem_root_identity(path)
            canonical_root = Path(root_identity.canonical_path)
            pending = (
                self.ledger.pending_registration(
                    channel_id=self.layout.channel_id,
                    root=canonical_root,
                )
                if self.ledger.path.is_file() and self.ledger.key_path.is_file()
                else None
            )
            # If the process died after the ownership reservation but before the
            # precondition record could persist its binding id, the ledger is the
            # owner-native recovery evidence.  Adopt that exact pending id rather
            # than creating a second reservation.
            if pending is not None and getattr(record, "binding_id", None) is None:
                binding_id = pending.vault_binding_id
            if pending is not None and pending.vault_binding_id != binding_id:
                raise RegistryError("first-vault bootstrap ownership reservation targets another binding")
            reservation_acquired = False
            try:
                if pending is None:
                    self.ledger.reserve(
                        channel_id=self.layout.channel_id,
                        vault_binding_id=binding_id,
                        root=canonical_root,
                        allow_same_channel_nested=False,
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
                reservation_acquired = True
                binder = getattr(precondition, "bind", None)
                if binder is not None and getattr(record, "binding_id", None) != binding_id:
                    record = binder(record, binding_id)

                content_complete = _first_vault_content_complete(path)
                result = recover() if content_complete else initialize()
                context = getattr(result, "context", None)
                if context is None or not context.is_selected:
                    raise RegistryError(
                        "first-vault initializer returned a non-selected vault context"
                    )
            except BaseException:
                if _first_vault_content_complete(path):
                    registration = self._new_registration(
                        canonical_root,
                        vault_binding_id=binding_id,
                        provenance=DEFAULT_PROVENANCE_FIRST_INITIALIZE,
                    )
                    try:
                        record = getattr(precondition, "content_effected")(
                            record,
                            vault_id=registration.vault_id or "",
                            local_instance_id=registration.local_instance_id or "",
                        )
                    except Exception:
                        pass
                else:
                    try:
                        getattr(precondition, "fail")(record)
                    except Exception:
                        pass
                    if reservation_acquired:
                        try:
                            self.ledger.release_pending(
                                binding_id,
                                _capability=_STORAGE_MUTATION_CAPABILITY,
                            )
                        except Exception:
                            pass
                raise

            if not _first_vault_content_complete(path):
                raise RegistryError("first-vault initializer returned before content was complete")
            materialized_root = Path(resolve_filesystem_root_identity(path).canonical_path)
            self.ledger.rebind_pending_to_materialized(
                binding_id,
                channel_id=self.layout.channel_id,
                root=materialized_root,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
            registration = self._new_registration(
                materialized_root,
                vault_binding_id=binding_id,
                provenance=DEFAULT_PROVENANCE_FIRST_INITIALIZE,
            )
            record = getattr(precondition, "content_effected")(
                record,
                vault_id=registration.vault_id or "",
                local_instance_id=registration.local_instance_id or "",
            )
            latest = self.registry.load()
            self.registry.register(
                registration,
                expected_revision=latest.revision,
                first_default_provenance=DEFAULT_PROVENANCE_FIRST_INITIALIZE,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
            self.ledger.activate(
                binding_id,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
            getattr(precondition, "complete")(
                record,
                vault_id=registration.vault_id or "",
                local_instance_id=registration.local_instance_id or "",
            )
            return registration, result

    def default_vault_service(self) -> InstanceDefaultVaultService:
        """Return the one service both production default producers share."""

        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        return InstanceDefaultVaultService(
            self.registry, capability=_STORAGE_MUTATION_CAPABILITY
        )

    def _register_first_locked(
        self,
        path: Path,
        *,
        current: RegistrySnapshot,
        first_default_provenance: str,
    ) -> VaultRegistration:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        self.registry.require_no_scalar_rollback_session()
        root_identity = resolve_filesystem_root_identity(path)
        canonical_root = Path(root_identity.canonical_path)
        pending = (
            self.ledger.pending_registration(
                channel_id=self.layout.channel_id,
                root=canonical_root,
            )
            if self.ledger.path.is_file() and self.ledger.key_path.is_file()
            else None
        )
        registration = self._new_registration(
            canonical_root,
            vault_binding_id=(
                pending.vault_binding_id if pending is not None else None
            ),
            provenance=first_default_provenance,
        )
        validate_registry_disjoint_from_content(
            self.layout.registry_path,
            [Path(registration.path)],
        )
        self.ledger.reserve(
            channel_id=self.layout.channel_id,
            vault_binding_id=registration.vault_binding_id,
            root=Path(registration.path),
            allow_same_channel_nested=False,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        # Registration and the explicit default land in one locked registry
        # revision: a crash between them would otherwise leave a registered
        # binding with no restart source, or a default with no registration.
        self.registry.register(
            registration,
            expected_revision=current.revision,
            first_default_provenance=first_default_provenance,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        self.ledger.activate(
            registration.vault_binding_id,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        return registration

    def _register_active_locked(
        self,
        path: Path,
        *,
        producer: str,
        current: RegistrySnapshot,
        allow_same_channel_nested: bool = False,
        first_default_provenance: str | None = None,
    ) -> VaultRegistration:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        if producer not in {"picker", "api", "cli", "import", "bootstrap", "direct-service"}:
            raise RegistryError("unknown registry producer")
        self.registry.require_no_scalar_rollback_session()
        root_identity = resolve_filesystem_root_identity(path)
        canonical_root = Path(root_identity.canonical_path)
        for existing in current.registrations.values():
            if same_filesystem_root(
                resolve_filesystem_root_identity(existing.path),
                root_identity,
            ):
                self.ledger.recover_or_require_active(
                    existing.vault_binding_id,
                    channel_id=self.layout.channel_id,
                    root=canonical_root,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
                return self._complete_authenticated_legacy_identity_locked(
                    existing, current=current, source_root=canonical_root,
                )
        pending = self.ledger.pending_registration(
            channel_id=self.layout.channel_id,
            root=canonical_root,
        )
        registration = self._new_registration(
            canonical_root,
            vault_binding_id=(
                pending.vault_binding_id if pending is not None else None
            ),
        )
        validate_registry_disjoint_from_content(
            self.layout.registry_path,
            [Path(item.path) for item in current.registrations.values()]
            + [Path(registration.path)],
        )
        self.ledger.reserve(
            channel_id=self.layout.channel_id,
            vault_binding_id=registration.vault_binding_id,
            root=Path(registration.path),
            allow_same_channel_nested=allow_same_channel_nested,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        self.registry.register(
            registration,
            expected_revision=current.revision,
            first_default_provenance=first_default_provenance,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        self.ledger.activate(
            registration.vault_binding_id,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        return registration

    def _complete_authenticated_legacy_identity_locked(
        self,
        registration: VaultRegistration,
        *,
        current: RegistrySnapshot,
        source_root: Path,
        host_owner: LegacyOwner | None = None,
    ) -> VaultRegistration:
        """Complete only receipt-materialized metadata from an already-owned source.

        Callers retain the producer lock and have admitted this selected root. Hold
        ownership through source inspection and the revision-checked registry commit;
        deployment's mount-blind materializer never calls this completion path.
        """

        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY
        from app.settings.locations import read_settings_mapping
        from app.config.locations import resolve_settings_file

        if (
            registration.extensions.get("provenance")
            != "authenticated_legacy_owner_inventory"
            or registration.extensions.get("status") != "initialized"
            or (registration.vault_id is not None and registration.local_instance_id is not None)
        ):
            return registration
        try:
            with self.ledger._locked():
                key = self.ledger._load_or_create_key_locked(allow_create=False)
                ownership = self.ledger._load_or_create_ledger_locked(key, allow_create=False)
                lease = ownership.leases.get(registration.vault_binding_id)
                if (
                    lease is None
                    or lease.channel_id != self.layout.channel_id
                    or lease.vault_binding_id != registration.vault_binding_id
                    or lease.state != "active"
                    or ownership.transfer is not None
                ):
                    raise RegistryError("authenticated legacy identity ownership refused")
                if host_owner is None:
                    admitted = self.ledger._matches_materialized_root(lease, source_root, key)
                else:
                    admitted = (
                        host_owner.channel_id == self.layout.channel_id
                        and host_owner.vault_binding_id == registration.vault_binding_id
                        and host_owner.receipt_digest is not None
                        and lease.owner_receipt_digest == host_owner.receipt_digest
                        and self.ledger._matches_host_validated_identity(lease, host_owner, key)
                    )
                if not admitted:
                    raise RegistryError("authenticated legacy identity ownership refused")
                if host_owner is not None and not self.ledger._matches_materialized_root(lease, source_root, key):
                    # The receipt admits the retained host binding, but does not
                    # authenticate content at a different local inode. Preserve
                    # unresolved metadata until a source-owning producer completes it.
                    return registration
                try:
                    identity = resolve_filesystem_root_identity(source_root)
                    # Missing settings or source IDs remain an unresolved legacy entry,
                    # preserving read-before-initialize and ordinary startup compatibility.
                    shared = resolve_settings_file(source_root, "vault.md")
                    local = resolve_settings_file(source_root, "local.md")
                    if not identity.materialized or not _first_vault_content_complete(
                        source_root, require_contained_paths=True,
                    ):
                        return registration
                    shared_metadata = read_settings_mapping(shared)
                    local_metadata = read_settings_mapping(local)
                    source_ids = (shared_metadata.get("vaultId"), local_metadata.get("localInstanceId"))
                    if any(value is None or (isinstance(value, str) and not value.strip()) for value in source_ids):
                        return registration
                    if (
                        shared_metadata.get("schema") != "design-handoff.vault.v1"
                        or local_metadata.get("schema") != "design-handoff.local.v1"
                        or any(
                            value is not None and not isinstance(value, str)
                            for value in source_ids
                        )
                    ):
                        raise ValueError("invalid initialized source metadata")
                    vault_id, local_instance_id = _read_vault_identity(source_root)
                    if vault_id is None or local_instance_id is None:
                        return registration
                    if (vault_id, local_instance_id) != (
                        str(shared_metadata.get("vaultId") or "").strip(),
                        str(local_metadata.get("localInstanceId") or "").strip(),
                    ):
                        raise ValueError("source identities changed during inspection")
                    if resolve_filesystem_root_identity(source_root) != identity:
                        raise ValueError("source root changed during identity inspection")
                except (OSError, ValueError, RuntimeError, yaml.YAMLError):
                    raise RegistryError("authenticated legacy identity source refused") from None
                if (
                    registration.vault_id not in {None, vault_id}
                    or registration.local_instance_id not in {None, local_instance_id}
                ):
                    raise RegistryError("authenticated legacy identity conflicts with retained metadata")
                updated = replace(
                    registration, vault_id=vault_id, local_instance_id=local_instance_id,
                )
                try:
                    self.registry.update_registration(
                        updated, expected_revision=current.revision,
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
                except RegistryRevisionConflict:
                    raise RegistryRevisionConflict("authenticated legacy identity registry revision changed") from None
                except (RegistryError, OSError):
                    raise RegistryError("authenticated legacy identity metadata commit refused") from None
                return updated
        except (LedgerError, FilesystemIdentityError):
            raise RegistryError("authenticated legacy identity ownership refused") from None

    def activate_authority(
        self,
        *,
        guard_receipt: ScalarRollbackGuardReceipt,
        inventory_path: Path,
        quiescence_proof: DeploymentQuiescenceProof,
        inject_failure_before_commit: bool = False,
    ) -> RegistrySnapshot:
        """Install all rollback guards in one durable registry activation."""

        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        # #5937 explicitly authorizes preserving the dormant TEST fence here.
        # The cutover's independent activation requirements remain unchanged.
        with _deployment_admission_locked(self.ledger.root), self._bootstrap_locked():
            _require_completed_dormant_ownership_preparation(self.ledger.root)
            bound_proof = _bind_legacy_owner_inventory_to_proof(
                inventory_path=inventory_path,
                quiescence_proof=quiescence_proof,
                channel=self.layout.channel_id,
                host_global_root=self.ledger.root,
            )
            bound_proof.require_valid(channel_id=self.layout.channel_id)
            guard_receipt.revalidate()
            current = self.registry.load()
            target_id = guard_receipt.rollback_vault_binding_id
            target = current.registrations.get(target_id or "")
            if (
                target is None
                or guard_receipt.rollback_vault_binding_id != target_id
                or not guard_receipt.gateway_authenticated
                or not guard_receipt.mutation_filtering
                or not guard_receipt.direct_api_port_absent
                or not guard_receipt.selected_mount_only
                or not guard_receipt.native_guard_fail_closed
            ):
                raise CapabilityNotReadyError(
                    "MVR-01C authority cutover guard receipt does not match the selected binding"
                )
            self.ledger.require_scalar_rollback_ready(
                channel_id=self.layout.channel_id,
                registrations={
                    binding_id: (
                        guard_receipt.selected_root
                        if binding_id == target_id
                        else None
                    )
                    for binding_id in current.registrations
                },
            )
            if inject_failure_before_commit:
                raise RegistryError("injected partial MVR-01C activation")
            _require_matching_compatibility_block(self.ledger.root)
            return self.registry.require_authoritative_activation(
                RegistryActivationProof(
                    rollback_exporter=True,
                    rollback_transformer=True,
                    previous_image_preflight=True,
                    rollback_vault_binding_id=target_id,
                    authenticated_gateway=guard_receipt.gateway_authenticated,
                    native_guard=guard_receipt.native_guard_fail_closed,
                    roll_forward_lineage=True,
                    compose_policy_sha256=guard_receipt.compose_policy_sha256,
                    gateway_policy_sha256=guard_receipt.gateway_policy_sha256,
                    native_launcher_sha256=guard_receipt.native_launcher_sha256,
                ),
                expected_revision=current.revision,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )

    def prepare_previous_scalar_image(self, legacy_path: Path) -> None:
        self._legacy_path = Path(legacy_path).expanduser().resolve(strict=False)
        # Loading proves that the rollback image remains readable without changing it.
        AppLocalSettingsStore(self._legacy_path).load()

    def production_read(self) -> AppLocalSettings:
        current = self.registry.load()
        if current.authority == REGISTRY_AUTHORITY_ACTIVE:
            return self.registry.app_local_view()
        return AppLocalSettingsStore(self._legacy_path).load()

    def merge_previous_scalar_image(self, legacy_path: Path) -> RegistrySnapshot:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        payload, authentication = self.registry.load_scalar_rollback_session()
        self.ledger.verify_scalar_rollback_session(
            payload,
            authentication,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        return self.registry.merge_scalar_rollback(
            legacy_path,
            session_payload=payload,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )

    def transfer_to(
        self, destination: InstanceRegistryRuntime, vault_binding_id: str,
        *, stop_and_prove: Callable[[], DeploymentQuiescenceProof] | None = None,
    ) -> str:
        return _ChannelTransferCoordinator(self, destination, stop_and_prove).transfer(vault_binding_id)

    def recover_transfer(self, destination: InstanceRegistryRuntime, *, stop_and_prove: Callable[[], DeploymentQuiescenceProof] | None = None) -> str:
        return _ChannelTransferCoordinator(self, destination, stop_and_prove).recover()

    def relocate(
        self,
        vault_binding_id: str,
        destination: Path,
    ) -> VaultRegistration:
        """MVR-06C production relocation: validate identity, reserve, drain, move, commit.

        Raises ``CapabilityNotReadyError`` (the MVR-06C consumer effect-lease floor) until
        the MVR-05 foreground and MVR-06B background consumers all hold the shared
        per-binding effect lease. See :mod:`app.instance.binding_relocation`.
        """

        from app.instance.binding_relocation import BindingRelocationCoordinator

        return BindingRelocationCoordinator(self).relocate(vault_binding_id, Path(destination))

    def recover_relocation(self) -> VaultRegistration | None:
        from app.instance.binding_relocation import BindingRelocationCoordinator

        return BindingRelocationCoordinator(self).recover()

    def remove(
        self,
        vault_binding_id: str,
        *,
        replacement_default_binding_id: str | None = None,
    ) -> RemovalTombstone:
        """MVR-06B production removal: reserve, drain, final-scan, tombstone, release.

        Sealed (``capability_not_ready``) until both the MVR-05 foreground and the
        MVR-06B background consumer floors are proven. See
        :mod:`app.instance.binding_removal`.
        """

        from app.instance.binding_removal import BindingRemovalCoordinator

        return BindingRemovalCoordinator(self).remove(
            vault_binding_id, replacement_default_binding_id=replacement_default_binding_id
        )

    def recover_removal(self) -> RemovalTombstone | None:
        from app.instance.binding_removal import BindingRemovalCoordinator

        return BindingRemovalCoordinator(self).recover()

    def reactivate_removed(
        self,
        root: Path,
    ) -> VaultRegistration:
        """MVR-06B same-channel tombstone reactivation with a full derived-state rebuild."""

        from app.instance.binding_removal import BindingReactivationCoordinator

        return BindingReactivationCoordinator(self).reactivate_root(root)

    def recover_reactivation(self) -> VaultRegistration | None:
        from app.instance.binding_removal import BindingReactivationCoordinator

        return BindingReactivationCoordinator(self).recover()

    def rehome_removed(
        self,
        destination: InstanceRegistryRuntime,
        root: Path,
        *,
        stop_and_prove: Callable[[], DeploymentQuiescenceProof] | None = None,
    ) -> str:
        """Cross-channel rehome of a tombstoned binding: reactivate, then govern transfer.

        Both legs are their own recoverable journals, and the transfer is the only way a
        destination binding is minted, so predecessor/successor lineage is always recorded.
        """

        reactivated = self.reactivate_removed(root)
        return self.transfer_to(
            destination, reactivated.vault_binding_id, stop_and_prove=stop_and_prove
        )

    def rotate_ledger_key(
        self,
        *,
        quiescence_proof: DeploymentQuiescenceProof | None = None,
        legacy_owner_inventory_path: Path | None = None,
        crash_after: str | None = None,
    ) -> LedgerSnapshot:
        """Rotate only inside the existing lease-bound all-owner drain fence."""

        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        if quiescence_proof is None:
            raise InstanceStatePreflightError("durable quiescence proof is required")
        if legacy_owner_inventory_path is None:
            raise InstanceStatePreflightError("complete drained legacy-owner inventory is required")
        expected_lease_path = _deployment_lease_path(self.ledger.root).resolve(strict=False)
        proof_lease_path = (
            None
            if quiescence_proof.lease_path is None
            else Path(quiescence_proof.lease_path).expanduser().resolve(strict=False)
        )
        inventory_path = Path(legacy_owner_inventory_path).expanduser().resolve(strict=False)
        ownership_root = self.ledger.root.expanduser().resolve(strict=False)

        def require_rotation_authority(
            current: LedgerSnapshot, live_roots: Mapping[str, Path]
        ) -> None:
            if (
                proof_lease_path != expected_lease_path
                or inventory_path.parent != ownership_root
                or quiescence_proof.controller_pid is None
                or quiescence_proof.controller_start_token is None
                or quiescence_proof.owner_receipt_digest is None
            ):
                raise InstanceStatePreflightError(
                    "key rotation authority is not bound to this host-global ownership root"
                )
            quiescence_proof.require_valid(channel_id=self.layout.channel_id)
            expected_controller = {
                "pid": quiescence_proof.controller_pid,
                "start_token": quiescence_proof.controller_start_token,
            }
            try:
                lease_metadata = expected_lease_path.lstat()
                lease = json.loads(expected_lease_path.read_text(encoding="utf-8"))
                if (
                    not stat.S_ISREG(lease_metadata.st_mode)
                    or lease_metadata.st_uid != os.geteuid()
                    or lease_metadata.st_mode & 0o777 != 0o600
                    or lease.get("schema") != _DEPLOYMENT_LEASE_SCHEMA
                    or lease.get("channel_id") != self.layout.channel_id
                    or lease.get("nonce") != quiescence_proof.nonce
                    or lease.get("phase") != "proved"
                    or lease.get("inventory_digest") != quiescence_proof.inventory_digest
                    or lease.get("all_consumers_stopped") is not True
                    or lease.get("controller") != expected_controller
                    or lease.get("owner_receipt_digest")
                    != quiescence_proof.owner_receipt_digest
                ):
                    raise ValueError
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                raise InstanceStatePreflightError(
                    "durable quiescence proof is required for key rotation"
                ) from exc
            fence = _read_deployment_fence(ownership_root, self.layout.channel_id)
            if (
                fence.get("deployment_nonce") != quiescence_proof.nonce
                or fence.get("controller") != lease.get("controller")
            ):
                raise InstanceStatePreflightError(
                    "key rotation quiescence proof does not match the active restart fence"
                )
            owners = _load_legacy_owner_inventory(
                inventory_path,
                registry=self.registry.load(),
                channel=self.layout.channel_id,
                quiescence_proof=quiescence_proof,
            )
            represented = {(owner.channel_id, owner.vault_binding_id) for owner in owners}
            live = {(lease.channel_id, binding_id) for binding_id, lease in current.leases.items()}
            owner_by_binding = {owner.vault_binding_id: owner for owner in owners}
            if (
                represented != live
                or any(
                    not same_filesystem_root(
                        resolve_filesystem_root_identity(owner_by_binding[binding_id].root),
                        resolve_filesystem_root_identity(live_root),
                    )
                    for binding_id, live_root in live_roots.items()
                )
            ):
                raise InstanceStatePreflightError(
                    "complete drained legacy-owner inventory does not match live ownership"
                )

        return self.ledger.rotate_key(
            precondition=require_rotation_authority,
            crash_after=crash_after,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )

    def require_initialized(self, vault_binding_id: str) -> VaultRegistration:
        registration = self.registry.lookup(vault_binding_id)
        if registration is None:
            raise RegistryError(f"unknown vault_binding_id: {vault_binding_id}")
        if registration.vault_id is None:
            raise CapabilityNotReadyError("uninitialized binding is read-only")
        return registration

    def complete_initialization(
        self,
        vault_binding_id: str,
        *,
        vault_id: str,
        local_instance_id: str,
    ) -> VaultRegistration:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        current = self.registry.lookup(vault_binding_id)
        if current is None:
            raise RegistryError(f"unknown vault_binding_id: {vault_binding_id}")
        if current.local_instance_id != local_instance_id:
            raise RegistryError("local clone identity does not match binding")
        updated = replace(
            current,
            vault_id=vault_id,
            extensions={**current.extensions, "status": "initialized"},
        )
        self.registry.update_registration(
            updated,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
        return updated

    def _new_registration(
        self,
        root: Path,
        *,
        vault_binding_id: str | None = None,
        provenance: str = "legacy_env_bootstrap",
    ) -> VaultRegistration:
        vault_id, local_instance_id = _read_vault_identity(root)
        identity = resolve_filesystem_root_identity(root)
        binding_id = vault_binding_id or f"binding-{uuid4()}"
        return VaultRegistration(
            vault_binding_id=binding_id,
            ref=f"path:{identity.canonical_path}",
            path=identity.canonical_path,
            vault_id=vault_id,
            local_instance_id=local_instance_id or f"local-{uuid4()}",
            extensions={
                "status": "initialized" if vault_id is not None else "uninitialized",
                "contentEpoch": 1,
                "provenance": provenance,
            },
        )


class _TransferSourceChannelLifecycle:
    """Reuse the canonical stopped-window proof, never a caller-authored producer list.

    ``stop_and_prove`` is the host process-control port. It must drive the existing
    deployment/native stopped-window protocol and return its canonical proof.
    With no port, only an already established stopped window can be consumed.
    """

    def __init__(
        self, *, stop_and_prove: Callable[[], DeploymentQuiescenceProof] | None = None
    ) -> None:
        self.stop_and_prove = stop_and_prove

    def drain(
        self,
        runtime: InstanceRegistryRuntime,
        source: VaultRegistration,
        *,
        include_compatibility: bool = False,
    ) -> dict[str, Any]:
        operations = runtime.require_binding_lifecycle_operations()
        try:
            return dict(operations.drain_outbox(
                vault_root=Path(source.path),
                binding_id=source.vault_binding_id,
                include_compatibility=include_compatibility,
            ))
        except Exception as exc:
            raise CapabilityNotReadyError(
                "source queues are not drained; ownership is unchanged"
            ) from exc

    def repair_compatibility(
        self, runtime: InstanceRegistryRuntime, source: VaultRegistration
    ) -> None:
        from app.instance.background_supervisor import (
            handoff_complete,
            repair_background_intent_for_transfer,
        )
        from app.instance.settings_rebind import SettingsRebindActivation

        snapshot = runtime.registry.load()
        if handoff_complete(snapshot):
            # MVR-06B: the retired ``settings_rebind.v1`` hook is replaced by the
            # schema-versioned MVR-06 intent hook, which repairs durable intent (and
            # drains the lifecycle through the same journal) before source retirement.
            repair_background_intent_for_transfer(runtime.registry, source.vault_binding_id)
        elif snapshot.settings_rebind is not None:
            SettingsRebindActivation.from_environment(runtime.registry).retire_for_transfer(
                source.vault_binding_id
            )

    def quiesce(
        self, runtime: InstanceRegistryRuntime, *, revalidate: bool = False
    ) -> dict[str, Any]:
        from app.instance.principal_fence import inventory_from_quiescence
        from app.instance.instance_state import _read_private_json

        root = runtime.ledger.root
        proof = (
            self.stop_and_prove()
            if self.stop_and_prove is not None and not revalidate
            else _load_deployment_quiescence_proof(root / "deployment-quiescence-proof.json")
        )
        proof.require_canonical_authority(
            channel_id=runtime.layout.channel_id,
            host_global_root=root,
            owner_receipt_path=root / "legacy-owner-inventory.json",
        )
        repository = Path(__file__).resolve().parents[2]
        inventory = inventory_from_quiescence(
            channel_id=runtime.layout.channel_id,
            quiescence_proof=asdict(proof),
            legacy_owner_inventory=_read_private_json(root / "legacy-owner-inventory.json"),
            compose_path=repository / "docker-compose.yaml",
            repo_root=repository,
        )
        payload = inventory.as_payload()
        payload["quiescence_nonce"] = proof.nonce
        # These effects run inside the discovered source processes. The canonical
        # host inventory proves all Python/Compose producers stopped, including
        # CLI invocations, and the restart fence covers the same population.
        payload["vault_bound_effects"] = {
            "api_cli_ingress": ["api", "cli", "companion-proxy"],
            "compatibility_watcher": ["watcher"],
            "scalar_worker_outbox_ingest": ["worker", "watcher"],
            "settings_reload": ["api", "watcher", "cli"],
            "heimdal_projection": ["heimdal-capture-watch", "worker"],
            "bootstrap_lifecycle": ["bootstrap-init"],
        }
        roles = {producer.role for producer in inventory.producers}
        if any(
            not set(required).issubset(roles)
            for required in payload["vault_bound_effects"].values()
        ):
            raise CapabilityNotReadyError("source lifecycle inventory is incomplete")
        return payload

    def release(self, runtime: InstanceRegistryRuntime, *, nonce: str, transfer_id: str) -> None:
        """Release only this transfer's stopped window after ownership activation.

        The retained source registry intent fences the retired binding after the
        temporary host-wide deployment fence is removed, so destination/global
        startup can proceed. The existing durable cleanup protocol owns deletion.
        """

        root = runtime.ledger.root
        with _deployment_admission_locked(root):
            public, compatibility = (
                _deployment_lease_path(root),
                _legacy_deployment_lease_path(root),
            )
            if not public.exists() and not compatibility.exists():
                if _deployment_fence_path(root, runtime.layout.channel_id).exists():
                    raise RegistryError("transfer cleanup has an orphan restart fence")
                return
            lease = (
                _read_deployment_lease(root)
                if public.exists()
                else _read_legacy_deployment_lease(root)
            )
            if lease.get("nonce") != nonce or lease.get("channel_id") != runtime.layout.channel_id:
                raise RegistryError("transfer cannot release another controller's stopped window")
            if lease.get("phase") != "cleanup":
                self.quiesce(runtime, revalidate=True)
                result = {
                    "channel": runtime.layout.channel_id,
                    "restart_fence_cleared": True,
                    "transfer_id": transfer_id,
                    "transfer_complete": True,
                }
                lease = {**lease, "phase": "cleanup", "result": result}
                _replace_private_json(public, lease)
                _replace_private_json(compatibility, _compatibility_block_payload(lease))
            else:
                result_payload = lease.get("result")
                if (
                    not isinstance(result_payload, dict)
                    or result_payload.get("transfer_id") != transfer_id
                ):
                    raise RegistryError("transfer cleanup receipt belongs to another operation")
            _complete_instance_state_deployment_cleanup(root)


class _ChannelTransferCoordinator:
    def __init__(
        self,
        source: InstanceRegistryRuntime,
        destination: InstanceRegistryRuntime,
        stop_and_prove: Callable[[], DeploymentQuiescenceProof] | None = None,
    ) -> None:
        self.source, self.destination = source, destination
        self.lifecycle = _TransferSourceChannelLifecycle(stop_and_prove=stop_and_prove)
        self.path = source.layout.root / "channel-transfer.json"

    def _validate_participants(self) -> None:
        if (
            self.source.ledger.root.resolve() != self.destination.ledger.root.resolve()
            or self.source.layout.channel_id == self.destination.layout.channel_id
            or self.source.registry.path.resolve() == self.destination.registry.path.resolve()
        ):
            raise RegistryError(
                "transfer requires distinct channels/registries and one host ledger"
            )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        import fcntl

        path = self.path.with_suffix(".lock")
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _save(self, intent: dict[str, Any], phase: str) -> None:
        intent["phase"] = phase
        from app.instance.instance_state import _atomic_private_write

        _atomic_private_write(self.path, json.dumps(intent, sort_keys=True).encode())
        _channel_transfer._fault_point(phase)

    def transfer(self, binding_id: str) -> str:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

        self._validate_participants()
        with self._locked():
            if self.path.exists():
                intent = self._load()
                if intent["source_binding_id"] != binding_id:
                    raise RegistryError("another source transfer requires reconciliation")
                self._require_operations_after_read_only_checks(intent)
            else:
                if (
                    self.lifecycle.stop_and_prove is None
                    and not (self.source.ledger.root / "deployment-quiescence-proof.json").exists()
                ):
                    raise CapabilityNotReadyError(
                        "source stopped-window lifecycle is required before transfer"
                    )
                source = self.source.require_initialized(binding_id)
                destination_binding_id = f"binding-{uuid4()}"
                self.source.ledger.require_transfer_destination(
                    source_binding_id=binding_id,
                    destination_channel_id=self.destination.layout.channel_id,
                    destination_binding_id=destination_binding_id,
                )
                snapshot = self.source.registry.load()
                if snapshot.registrations.get(binding_id) != source:
                    raise RegistryError("source changed while preparing transfer")
                with self.source.ledger.active_binding_fence(
                    binding_id, channel_id=self.source.layout.channel_id, root=Path(source.path)
                ):
                    # Preserve the source channel/root lease guard before reporting
                    # a missing provider, then fail before the first registry write.
                    self.source.require_binding_lifecycle_operations()
                    if "bindingRevision" not in source.extensions:
                        source = replace(
                            source,
                            extensions={**source.extensions, "bindingRevision": snapshot.revision},
                        )
                        self.source.registry.commit_state(
                            registrations={**snapshot.registrations, binding_id: source},
                            expected_revision=snapshot.revision,
                            _capability=_STORAGE_MUTATION_CAPABILITY,
                        )

                intent = {
                    "schema": _channel_transfer.SCHEMA,
                    "source_channel": self.source.layout.channel_id,
                    "destination_channel": self.destination.layout.channel_id,
                    "source_instance": self.source.registry.load().app_install_id,
                    "destination_instance": self.destination.registry.load().app_install_id,
                    "source_binding_id": binding_id,
                    "destination_binding_id": destination_binding_id,
                    "source": asdict(source),
                    "compatibility_source": (self.source.registry.load().settings_rebind or {}).get(
                        "candidateBindingId"
                    )
                    == binding_id,
                }
                self._save(intent, "intent")
            return self._resume(intent)

    def recover(self) -> str:
        self._validate_participants()
        with self._locked():
            intent = self._load()
            self._require_operations_after_read_only_checks(intent)
            return self._resume(intent)

    def _require_operations_after_read_only_checks(self, intent: dict[str, Any]) -> None:
        # `_resume` historically refused changed source identity before its first
        # durable transition. Preserve that read-only error order when composition
        # is missing, then fail closed before mutation or any drain effect.
        if _channel_transfer.PHASES.index(intent["phase"]) < _channel_transfer.PHASES.index(
            "ingress_closed"
        ):
            source = VaultRegistration(**intent["source"])
            snapshot = self.source.registry.load()
            if snapshot.registrations.get(source.vault_binding_id) != source:
                raise RegistryError("source identity or provenance changed after transfer intent")
        self.source.require_binding_lifecycle_operations()

    def _load(self) -> dict[str, Any]:
        from app.instance.instance_state import _read_private_json

        intent = _read_private_json(self.path)
        source_record = intent.get("source")
        if not isinstance(source_record, dict):
            raise RegistryError("transfer intent has no source identity")
        if (
            intent.get("schema") != _channel_transfer.SCHEMA
            or intent.get("phase") not in _channel_transfer.PHASES
            or intent.get("source_channel") != self.source.layout.channel_id
            or intent.get("destination_channel") != self.destination.layout.channel_id
            or intent.get("source_instance") != self.source.registry.load().app_install_id
            or intent.get("destination_instance") != self.destination.registry.load().app_install_id
            or intent.get("source_binding_id") != source_record.get("vault_binding_id")
        ):
            raise RegistryError("source-owned transfer intent does not match participants")
        return intent

    def _resume(self, intent: dict[str, Any]) -> str:
        from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY
        from app.instance.binding_effect_lease import BindingEffectLeaseManager

        source = VaultRegistration(**intent["source"])
        source_id, destination_id = source.vault_binding_id, intent["destination_binding_id"]

        def before(phase: str) -> bool:
            return _channel_transfer.PHASES.index(intent["phase"]) < _channel_transfer.PHASES.index(phase)

        if before("ingress_closed"):
            snapshot = self.source.registry.load()
            if snapshot.registrations.get(source_id) != source:
                raise RegistryError("source identity or provenance changed after transfer intent")
            self.source.registry.commit_state(
                registrations=snapshot.registrations,
                extensions={
                    **snapshot.extensions,
                    "channelTransfer": {
                        "schema": _channel_transfer.SCHEMA,
                        "source_binding_id": source_id,
                        "destination_binding_id": destination_id,
                    },
                },
                expected_revision=snapshot.revision,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
            self._save(intent, "ingress_closed")
        if before("rows_drained"):
            intent["drain_receipt"] = self.lifecycle.drain(
                self.source, source, include_compatibility=intent["compatibility_source"]
            )
            self._save(intent, "rows_drained")
        if before("compatibility_repaired"):
            self.lifecycle.repair_compatibility(self.source, source)
            self._save(intent, "compatibility_repaired")
        if before("producers_stopped"):
            intent["inventory"] = self.lifecycle.quiesce(self.source)
            # Compatibility repair and watcher shutdown can emit final source
            # events. Drain them under the original ID before the floor moves.
            intent["final_drain_receipt"] = self.lifecycle.drain(
                self.source, source, include_compatibility=intent["compatibility_source"]
            )
            self._save(intent, "producers_stopped")
        # Revalidate the stopped proof on every resumed run. A missing fence or
        # restarted source never reaches a new ownership transition.
        if before("ownership_activated"):
            self.lifecycle.quiesce(self.source, revalidate=True)
        if before("floor_advanced"):
            for runtime in (self.source, self.destination):
                runtime.registry.advance_foreground_ownership_floor(
                    _capability=_STORAGE_MUTATION_CAPABILITY
                )
            self._save(intent, "floor_advanced")
        if before("ownership_reserved"):
            reservation = self.source.ledger.load().transfer
            if reservation is None:
                if self.source.registry.load().registrations.get(source_id) != source:
                    raise RegistryError(
                        "source identity or provenance changed before ownership reservation"
                    )
                leases = BindingEffectLeaseManager.for_runtime(
                    registry_store=self.source.registry,
                    ownership_root=self.source.ledger.root,
                    state_root=self.source.layout.root / "binding-effect-leases",
                )
                with leases.exclusive_change(
                    source_id, channel_id=self.source.layout.channel_id, root=Path(source.path)
                ):
                    # All shared foreground/worker effects are out before source
                    # ownership is withdrawn. No effect can acquire it afterwards.
                    reservation = self.source.ledger.begin_transfer(
                        source_binding_id=source_id,
                        destination_channel_id=self.destination.layout.channel_id,
                        destination_binding_id=destination_id,
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
            if (
                reservation.source_binding_id != source_id
                or reservation.source_channel_id != self.source.layout.channel_id
                or reservation.destination_binding_id != destination_id
                or reservation.destination_channel_id != self.destination.layout.channel_id
            ):
                raise RegistryError("ownership reservation belongs to another transfer")
            intent["transfer_id"] = reservation.transfer_id
            intent["lineage"] = asdict(
                TransferLineage(
                    source_id,
                    destination_id,
                    source.local_instance_id,
                    source.vault_id,
                    self.source.layout.channel_id,
                    self.destination.layout.channel_id,
                    self.source.registry.load().revision + 1,
                    self.destination.registry.load().revision + 1,
                    reservation.transfer_id,
                )
            )
            self._save(intent, "ownership_reserved")
        lineage = TransferLineage(**intent["lineage"])
        if before("source_retired"):
            snapshot = self.source.registry.load()
            if source_id in snapshot.registrations:
                if snapshot.registrations[source_id] != source:
                    raise RegistryError("source identity or provenance changed before retirement")
                self.source.registry.remove_registration(
                    source_id,
                    clear_default=snapshot.default_vault_binding_id == source_id,
                    transfer_lineage=lineage,
                    expected_revision=snapshot.revision,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
            elif (
                source_id not in snapshot.removal_tombstones
                or lineage not in snapshot.transfer_lineage
            ):
                raise RegistryError("source retirement is not recoverable")
            self._save(intent, "source_retired")
        if before("destination_registered"):
            snapshot = self.destination.registry.load()
            registration = replace(
                source,
                vault_binding_id=destination_id,
                ref=f"transfer:{destination_id}",
                extensions={
                    **source.extensions,
                    "provenance": "channel_transfer",
                    "bindingRevision": 1,
                },
            )
            if destination_id not in snapshot.registrations:
                self.destination.registry.commit_state(
                    registrations={**snapshot.registrations, destination_id: registration},
                    transfer_lineage=(*snapshot.transfer_lineage, lineage),
                    expected_revision=snapshot.revision,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
            elif (
                snapshot.registrations[destination_id] != registration
                or lineage not in snapshot.transfer_lineage
            ):
                raise RegistryError("destination identity or lineage diverged")
            self._save(intent, "destination_registered")
        if before("ownership_activated"):
            owner = self.source.ledger.active_owner(destination_id)
            if owner is None:
                self.source.ledger.activate_transfer(_capability=_STORAGE_MUTATION_CAPABILITY)
            elif owner.channel_id != self.destination.layout.channel_id:
                raise RegistryError("destination ownership diverged")
            self._save(intent, "ownership_activated")
        if before("control_released"):
            self.lifecycle.release(
                self.source,
                nonce=intent["inventory"]["quiescence_nonce"],
                transfer_id=intent["transfer_id"],
            )
            self._save(intent, "control_released")
        if before("complete"):
            self._save(intent, "complete")
        return destination_id


def _first_vault_content_complete(path: Path, *, require_contained_paths: bool = False) -> bool:
    """Detect owner-native completion without importing the API route."""

    settings = Path(path).expanduser().resolve(strict=False) / "settings"
    required = (
        "vault.md",
        "paths.md",
        "workflow.md",
        "design-handoff.md",
        "companion-ui.md",
        "local.md",
    )
    if not settings.is_dir():
        return False
    if require_contained_paths:
        from app.config.locations import resolve_settings_file

        return all(resolve_settings_file(path, filename).is_file() for filename in required)
    return all((settings / filename).is_file() for filename in required)


def _load_active_registry_runtime(
    *,
    registry_path: Path,
    ownership_root: Path,
    channel: str,
) -> InstanceRegistryRuntime:
    """Construct an existing active runtime inside the protected storage boundary."""

    return InstanceRegistryRuntime(
        InstanceStateLayout(
            root=registry_path.parent,
            channel_id=channel,
            registry_path=registry_path,
        ),
        OwnershipLedger(ownership_root),
        initialize_layout=False,
    )


def open_api_registry_runtime(
    registry_path: Path,
    *,
    ownership_root: Path,
    channel: str,
) -> InstanceRegistryRuntime:
    """Open the protected runtime for an already-bound API instance.

    The API route consumes this factory instead of importing the protected instance-state
    and ownership modules directly.  The runtime module remains the sanctioned importer and
    the route receives only the production authority it needs.
    """

    return InstanceRegistryRuntime(
        InstanceStateLayout(
            root=registry_path.parent,
            channel_id=channel,
            registry_path=registry_path,
        ),
        OwnershipLedger(ownership_root),
        initialize_layout=False,
    )


def _read_vault_identity(root: Path) -> tuple[str | None, str | None]:
    def frontmatter(path: Path) -> dict[str, object]:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            return {}
        parts = text.split("---", 2)
        value = yaml.safe_load(parts[1]) or {}
        return value if isinstance(value, dict) else {}

    shared = frontmatter(root / "settings" / "vault.md")
    local = frontmatter(root / "settings" / "local.md")
    vault_id = str(shared.get("vaultId") or "").strip() or None
    local_instance_id = str(local.get("localInstanceId") or "").strip() or None
    return vault_id, local_instance_id


def _read_revision(registry_path: Path, consumer: str) -> int:
    if consumer not in {"api", "worker", "watcher", "heimdal-capture-watch"}:
        raise RegistryError("unknown instance-state consumer")
    snapshot = VaultRegistryStore(registry_path).load()
    print(
        json.dumps(
            {
                "consumer": consumer,
                "revision": snapshot.revision,
                "path_identity": str(registry_path.resolve(strict=False)),
            },
            sort_keys=True,
        )
    )
    return 0


def _preflight_runtime(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    consumer: str,
) -> int:
    consumers = {"api", "worker", "watcher", "heimdal-capture-watch"}
    if consumer not in consumers:
        raise RegistryError("unknown instance-state consumer")
    layout = InstanceStateLayout.for_channel(instance_state_root, channel)
    configured_roots = [
        value
        for name in ("VAULT_ROOT", f"VAULT_ROOT_{channel.upper()}")
        if (value := os.getenv(name, "").strip())
    ]
    # Reject a content-owned registry override before creating any state there.
    validate_registry_disjoint_from_content(
        layout.registry_path,
        [Path(value) for value in configured_roots],
    )
    if not instance_state_root.is_dir() or not host_global_root.is_dir():
        raise RegistryError("instance-state and host-global mounts must already exist")
    if _any_deployment_lease_exists(host_global_root):
        raise RegistryError("host-global deployment lease blocks every runtime consumer")
    if _deployment_fence_path(host_global_root, channel).exists():
        raise RegistryError("channel restart is fenced pending instance-state finalization")
    preflight_instance_state(
        layout,
        consumer_paths={name: layout.registry_path for name in consumers},
    )
    runtime = InstanceRegistryRuntime.for_paths(
        layout,
        host_global_root,
        initialize_layout=False,
    )
    runtime.registry.require_no_scalar_rollback_session()
    _require_runtime_floor(runtime.registry.load(), scalar_runtime=False)
    if consumer in _background_consumers():
        # MVR-06A: once the MVR-06 floor is recorded, a background consumer may start
        # only under one complete, valid delegated background-role and intent lineage.
        # Before the floor this returns None and the legacy path is unchanged.
        _require_background_authority(layout.registry_path)
    ledger = runtime.ledger.require_existing()
    if not ledger.legacy_bootstrap_complete:
        raise RegistryError("host-global legacy owner inventory bootstrap is incomplete")
    if consumer in _background_consumers():
        _start_background_supervisor(runtime, consumer)
    known_roots = [Path(item.path) for item in runtime.registry.load().registrations.values()]
    validate_registry_disjoint_from_content(
        layout.registry_path,
        [Path(value) for value in configured_roots] + known_roots,
    )
    transfer_path = layout.root / "channel-transfer.json"
    if transfer_path.exists():
        from app.instance.instance_state import _read_private_json
        transfer = _read_private_json(transfer_path)
        source_record = transfer.get("source")
        retired_root = source_record.get("path") if isinstance(source_record, dict) else None
        if retired_root and any(
            same_filesystem_root(resolve_filesystem_root_identity(value), resolve_filesystem_root_identity(retired_root))
            for value in configured_roots
        ):
            raise RegistryError("retiring source binding is restart-fenced; select another binding explicitly")
    if configured_roots:
        watcher_root = os.getenv("WATCHER_VAULT_PATH", "").strip() or configured_roots[0]
        registration = runtime.bootstrap_env_binding(
            vault_root=Path(configured_roots[0]),
            watcher_vault_path=Path(watcher_root),
            legacy_owner_receipt_path=(
                host_global_root / "legacy-owner-inventory.json"
            ),
        )
        binding_id: str | None = registration.vault_binding_id
    else:
        binding_id = None
    print(
        json.dumps(
            {
                "channel": channel,
                "consumer": consumer,
                "registry_path": str(layout.registry_path),
                "vault_binding_id": binding_id,
            },
            sort_keys=True,
        )
    )
    return 0


def _require_runtime_floor(snapshot: RegistrySnapshot, *, scalar_runtime: bool) -> None:
    floors = snapshot.extensions.get("runtimeFloors") or {}
    if not isinstance(floors, dict):
        raise RegistryError("runtime floors are invalid")
    minimum = str(floors.get("minimumRuntimeSchema") or "").strip()
    if scalar_runtime and minimum and minimum != "scalar":
        raise CapabilityNotReadyError(
            "minimum runtime schema blocks scalar API/worker before database or queue startup"
        )
    # MVR-03: once the delegated-principal record is authoritative, an earlier
    # credential-only image cannot be booted. It has no producer for the role record and
    # would resolve requests with no principal at all, so scalar rollback must refuse it.
    # Lowering this floor requires a later explicitly verified reversible migration; a
    # scalar rollback may never do it.
    principal_floor = str(floors.get(MINIMUM_RUNTIME_PRINCIPAL_KEY) or "").strip()
    if scalar_runtime and principal_floor:
        raise CapabilityNotReadyError(
            "minimum runtime principal blocks a credential-only scalar image; use a "
            "compatible roll-forward image instead of scalar rollback"
        )
    foreground_floor = floors.get("minimumForegroundOwnership")
    if foreground_floor is not None and (foreground_floor != "mvr05c.v1" or scalar_runtime):
        raise CapabilityNotReadyError("foreground ownership floor requires a compatible runtime")
    settings_rebind_floor = str(
        floors.get(MINIMUM_SETTINGS_REBIND_RUNTIME_KEY) or ""
    ).strip()
    if settings_rebind_floor:
        if settings_rebind_floor != MINIMUM_SETTINGS_REBIND_RUNTIME:
            raise CapabilityNotReadyError(
                "settings rebind runtime floor blocks this API/watcher image before start"
            )
        if scalar_runtime:
            raise CapabilityNotReadyError(
                "settings rebind runtime floor blocks every legacy scalar writer"
            )


def _preflight_scalar_rollback(
    *,
    channel: str,
    registry_path: Path,
    host_global_root: Path,
    rollback_vault_binding_id: str,
    legacy_path: Path,
    selected_root: Path,
    compose_base: Path,
    compose_overlay: Path,
    gateway_config: Path,
    native_launcher: Path,
) -> int:
    if not host_global_root.is_dir():
        raise RegistryError("host-global ownership mount is missing")
    with _deployment_admission_locked(host_global_root):
        return _preflight_scalar_rollback_locked(
            channel=channel,
            registry_path=registry_path,
            host_global_root=host_global_root,
            rollback_vault_binding_id=rollback_vault_binding_id,
            legacy_path=legacy_path,
            selected_root=selected_root,
            compose_base=compose_base,
            compose_overlay=compose_overlay,
            gateway_config=gateway_config,
            native_launcher=native_launcher,
        )


def _preflight_scalar_rollback_locked(
    *,
    channel: str,
    registry_path: Path,
    host_global_root: Path,
    rollback_vault_binding_id: str,
    legacy_path: Path,
    selected_root: Path,
    compose_base: Path,
    compose_overlay: Path,
    gateway_config: Path,
    native_launcher: Path,
) -> int:
    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    if _any_deployment_lease_exists(host_global_root) or any(
        host_global_root.glob("deployment-*-restart-fence.json")
    ):
        raise RegistryError("scalar rollback is blocked by a deployment lease or restart fence")
    store = VaultRegistryStore(registry_path)
    producer_lock = registry_path.parent / "bootstrap.lock"
    descriptor = os.open(
        producer_lock,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "a+b", closefd=True) as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            snapshot = store.load()
            _require_runtime_floor(snapshot, scalar_runtime=True)
            ledger = OwnershipLedger(host_global_root)
            target = snapshot.registrations.get(rollback_vault_binding_id)
            if target is None:
                raise RegistryError("scalar rollback target is not registered")
            ledger.require_scalar_rollback_ready(
                channel_id=channel,
                registrations={
                    binding_id: (
                        selected_root
                        if binding_id == rollback_vault_binding_id
                        else None
                    )
                    for binding_id in snapshot.registrations
                },
            )
            floor = snapshot.extensions.get("scalarRollback")
            if not isinstance(floor, dict):
                raise RegistryError("active registry scalar rollback floor is invalid")
            guard_receipt = preflight_scalar_rollback_guard(
                compose_base=compose_base,
                compose_overlay=compose_overlay,
                gateway_config=gateway_config,
                native_launcher=native_launcher,
                rollback_vault_binding_id=rollback_vault_binding_id,
                selected_root=selected_root,
            )
            if (
                guard_receipt.compose_policy_sha256
                != floor.get("composePolicySha256")
                or guard_receipt.gateway_policy_sha256
                != floor.get("gatewayPolicySha256")
                or guard_receipt.native_launcher_sha256
                != floor.get("nativeLauncherSha256")
            ):
                raise RegistryError(
                    "scalar rollback policy does not match the activated floor"
                )
            registry_export_sha256 = hashlib.sha256(
                store.rollback_export_path.read_bytes()
            ).hexdigest()
            floors = snapshot.extensions.get("runtimeFloors") or {}
            if not isinstance(floors, dict):
                raise RegistryError("runtime floors are invalid")
            session_invariants: dict[str, object] = {
                "schema": "agentic-pkm.scalar-roll-forward-lineage.v1",
                "registrySchema": snapshot.schema,
                "forkRegistryRevision": snapshot.revision,
                "rollbackVaultBindingId": rollback_vault_binding_id,
                "minimumRuntimeSchema": floors.get("minimumRuntimeSchema"),
                "registryExportSha256": registry_export_sha256,
                "legacySelectedPath": str(selected_root),
                "composePolicySha256": guard_receipt.compose_policy_sha256,
                "gatewayPolicySha256": guard_receipt.gateway_policy_sha256,
                "nativeLauncherSha256": guard_receipt.native_launcher_sha256,
            }
            if store.scalar_rollback_session_path.exists():
                payload, authentication = store.load_scalar_rollback_session()
                ledger.verify_scalar_rollback_session(
                    payload,
                    authentication,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
                if (
                    any(
                        payload.get(key) != value
                        for key, value in session_invariants.items()
                    )
                    or re.fullmatch(
                        r"[0-9a-f]{64}",
                        str(payload.get("initialExportSha256") or ""),
                    )
                    is None
                ):
                    raise RegistryError(
                        "existing scalar rollback session does not match this retry"
                    )
                # The old API may already have changed its valid scalar file;
                # the signed initial digest remains lineage, not a retry-time
                # immutability assertion.
                if not legacy_path.is_file():
                    raise RegistryError(
                        "existing scalar rollback projection is missing"
                    )
                legacy = AppLocalSettingsStore(legacy_path).load()
                if set(legacy.known_vaults) != {target.ref}:
                    raise RegistryError(
                        "existing scalar rollback projection escaped the selected binding"
                    )
                selected = legacy.known_vaults[target.ref]
                if (
                    selected.path != str(selected_root)
                    or selected.vault_id != target.vault_id
                    or selected.local_instance_id != target.local_instance_id
                    or legacy.last_active_vault_ref not in (None, target.ref)
                ):
                    raise RegistryError(
                        "existing scalar rollback projection identity diverged"
                    )
            else:
                store.materialize_legacy_rollback(
                    legacy_path,
                    rollback_vault_binding_id=rollback_vault_binding_id,
                    selected_runtime_path=selected_root,
                )
                projection_sha256 = hashlib.sha256(
                    legacy_path.read_bytes()
                ).hexdigest()
                payload = session_invariants | {
                    "initialExportSha256": projection_sha256,
                }
                authentication = ledger.authenticate_scalar_rollback_session(
                    payload,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
                guard_receipt.revalidate()
                if _any_deployment_lease_exists(host_global_root) or any(
                    host_global_root.glob("deployment-*-restart-fence.json")
                ):
                    raise RegistryError(
                        "scalar rollback is blocked by a deployment lease or restart fence"
                    )
                store.install_scalar_rollback_session(
                    payload=payload,
                    authentication=authentication,
                    expected_revision=snapshot.revision,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
            guard_receipt.revalidate()
            if _any_deployment_lease_exists(host_global_root) or any(
                host_global_root.glob("deployment-*-restart-fence.json")
            ):
                raise RegistryError(
                    "scalar rollback is blocked by a deployment lease or restart fence"
                )
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    print(
        json.dumps(
            {
                "registry_revision": snapshot.revision,
                "rollback_vault_binding_id": rollback_vault_binding_id,
                "legacy_projection": str(legacy_path),
            },
            sort_keys=True,
        )
    )
    return 0


def _activate_mvr01c_authority(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    rollback_vault_binding_id: str,
    selected_root: Path,
    compose_base: Path,
    compose_overlay: Path,
    gateway_config: Path,
    native_launcher: Path,
    inventory_path: Path,
    quiescence_proof_path: Path,
) -> int:
    proof = _load_deployment_quiescence_proof(quiescence_proof_path)
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(instance_state_root, channel),
        host_global_root,
        initialize_layout=False,
    )
    receipt = preflight_scalar_rollback_guard(
        compose_base=compose_base,
        compose_overlay=compose_overlay,
        gateway_config=gateway_config,
        native_launcher=native_launcher,
        rollback_vault_binding_id=rollback_vault_binding_id,
        selected_root=selected_root,
    )
    activated = runtime.activate_authority(
        guard_receipt=receipt,
        inventory_path=inventory_path,
        quiescence_proof=proof,
    )
    print(
        json.dumps(
            {
                "authority": activated.authority,
                "registry_revision": activated.revision,
                "rollback_vault_binding_id": rollback_vault_binding_id,
            },
            sort_keys=True,
        )
    )
    return 0


def _load_deployment_quiescence_proof(path: Path) -> DeploymentQuiescenceProof:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        controller = payload.get("controller")
        if not isinstance(controller, dict):
            raise ValueError
        return DeploymentQuiescenceProof(
            channel_id=str(payload["channel_id"]),
            nonce=str(payload["nonce"]),
            inventory_digest=str(payload["inventory_digest"]),
            lease_path=Path(str(payload["lease_path"])),
            controller_pid=int(controller["pid"]),
            controller_start_token=str(controller["start_token"]),
            owner_receipt_digest=(
                str(payload["owner_receipt_digest"])
                if payload.get("owner_receipt_digest") is not None
                else None
            ),
            controller_namespace_digest=payload.get("controller_namespace_digest"),
            native_execution_context=payload.get("native_execution_context"),
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError(
            "durable quiescence proof is required"
        ) from exc


_SCALAR_ROLL_FORWARD_RECEIPT_SCHEMA = (
    "agentic-pkm.scalar-roll-forward-deployment-receipt.v1"
)
_MISSING_SCALAR_ROLL_FORWARD_RECEIPT = object()


def _same_optional_scalar_roll_forward_receipt(
    left: Mapping[str, object],
    right: Mapping[str, object],
) -> bool:
    return (
        ("scalar_roll_forward" in left)
        == ("scalar_roll_forward" in right)
        and (
            "scalar_roll_forward" not in left
            or left["scalar_roll_forward"] == right["scalar_roll_forward"]
        )
    )


def _scalar_roll_forward_receipt_matches_registry(
    receipt: Mapping[str, object],
    registry: RegistrySnapshot,
) -> bool:
    lineage = registry.extensions.get("scalarRollForwardLineage")
    floor = registry.extensions.get("scalarRollback")
    fork_revision = receipt.get("fork_registry_revision")
    merged_revision = receipt.get("merged_registry_revision")
    if (
        receipt.get("schema") != _SCALAR_ROLL_FORWARD_RECEIPT_SCHEMA
        or receipt.get("status") not in {"prepared", "merged"}
        or not isinstance(receipt.get("deployment_nonce"), str)
        or not isinstance(receipt.get("channel_id"), str)
        or not isinstance(receipt.get("rollback_vault_binding_id"), str)
        or not isinstance(fork_revision, int)
        or not isinstance(merged_revision, int)
        or re.fullmatch(
            r"[0-9a-f]{64}",
            str(receipt.get("session_sha256") or ""),
        )
        is None
        or merged_revision != fork_revision + 1
    ):
        return False
    if receipt.get("status") == "prepared":
        return registry.revision == fork_revision
    if (
        not isinstance(lineage, list)
        or not lineage
        or not isinstance(lineage[-1], dict)
        or not isinstance(floor, dict)
    ):
        return False
    latest = lineage[-1]
    return (
        registry.revision == merged_revision
        and latest.get("vaultBindingId")
        == receipt["rollback_vault_binding_id"]
        and latest.get("forkRegistryRevision")
        == fork_revision
        and latest.get("mergedRegistryRevision")
        == merged_revision
        and floor.get("targetVaultBindingId")
        == receipt["rollback_vault_binding_id"]
        and floor.get("forkRegistryRevision")
        == merged_revision
    )


def _scalar_roll_forward_receipt_can_resume(
    receipt: Mapping[str, object],
    registry: RegistrySnapshot,
) -> bool:
    return _scalar_roll_forward_receipt_matches_registry(
        receipt,
        registry,
    ) or (
        receipt.get("status") == "prepared"
        and _scalar_roll_forward_receipt_matches_registry(
            dict(receipt) | {"status": "merged"},
            registry,
        )
    )


def _write_scalar_roll_forward_receipt(
    host_global_root: Path,
    lease: Mapping[str, object],
    receipt: Mapping[str, object],
) -> dict[str, object]:
    updated = dict(lease) | {"scalar_roll_forward": dict(receipt)}
    _replace_private_json(_deployment_lease_path(host_global_root), updated)
    _replace_private_json(
        _legacy_deployment_lease_path(host_global_root),
        _compatibility_block_payload(updated),
    )
    return updated


def _scalar_roll_forward_receipt_can_advance(
    previous: object,
    current: object,
) -> bool:
    if not isinstance(current, dict):
        return False
    current_status = current.get("status")
    if (
        current.get("schema") != _SCALAR_ROLL_FORWARD_RECEIPT_SCHEMA
        or current_status not in {"prepared", "merged"}
    ):
        return False
    if previous is _MISSING_SCALAR_ROLL_FORWARD_RECEIPT:
        return current_status == "prepared"
    if not isinstance(previous, dict) or previous.get("status") != "prepared":
        return False
    return current_status == "merged" and {
        key: value for key, value in current.items() if key != "status"
    } == {
        key: value for key, value in previous.items() if key != "status"
    }


def _roll_forward_scalar_rollback(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    legacy_path: Path,
    inventory_path: Path,
    quiescence_proof_path: Path,
) -> int:
    """Merge a scalar fork only inside the existing host-wide stopped window."""

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    state_mount = _assert_mount_root(instance_state_root, "instance-state")
    ownership_root = _assert_mount_root(host_global_root, "host-global")
    layout = InstanceStateLayout.for_channel(state_mount, channel)
    layout.require_existing()
    with _deployment_admission_locked(ownership_root):
        with _producer_transition_locked(layout):
            proof = _load_deployment_quiescence_proof(quiescence_proof_path)
            _bind_legacy_owner_inventory_to_proof(
                inventory_path=inventory_path,
                quiescence_proof=proof,
                channel=channel,
                host_global_root=ownership_root,
            )
            runtime = InstanceRegistryRuntime.for_paths(
                layout,
                ownership_root,
                initialize_layout=False,
            )
            current = runtime.registry.load()
            lease = _read_deployment_lease(ownership_root)
            _require_matching_compatibility_block(
                ownership_root,
                lease,
                reconcile_from_previous_phase=True,
            )
            if (
                lease.get("phase") != "proved"
                or lease.get("channel_id") != channel
                or lease.get("nonce") != proof.nonce
            ):
                raise InstanceStatePreflightError(
                    "scalar roll-forward requires the proved deployment lease"
                )
            runtime.ledger.require_scalar_rollback_ready(
                channel_id=channel,
                registrations={
                    binding_id: None for binding_id in current.registrations
                },
            )
            receipt_value = lease.get("scalar_roll_forward")
            if "scalar_roll_forward" not in lease:
                session_path = runtime.registry.scalar_rollback_session_path
                if not session_path.is_file():
                    raise RegistryError(
                        "scalar roll-forward requires its authenticated session"
                    )
                payload, authentication = (
                    runtime.registry.load_scalar_rollback_session()
                )
                runtime.ledger.verify_scalar_rollback_session(
                    payload,
                    authentication,
                    _capability=_STORAGE_MUTATION_CAPABILITY,
                )
                binding_id = str(
                    payload.get("rollbackVaultBindingId") or ""
                )
                if (
                    not binding_id
                    or payload.get("forkRegistryRevision") != current.revision
                    or binding_id not in current.registrations
                ):
                    raise RegistryError(
                        "scalar roll-forward session does not match the registry"
                    )
                receipt: dict[str, object] = {
                    "schema": _SCALAR_ROLL_FORWARD_RECEIPT_SCHEMA,
                    "status": "prepared",
                    "deployment_nonce": proof.nonce,
                    "channel_id": channel,
                    "rollback_vault_binding_id": binding_id,
                    "fork_registry_revision": current.revision,
                    "merged_registry_revision": current.revision + 1,
                    "session_sha256": hashlib.sha256(
                        session_path.read_bytes()
                    ).hexdigest(),
                }
                lease = _write_scalar_roll_forward_receipt(
                    ownership_root,
                    lease,
                    receipt,
                )
            elif not isinstance(receipt_value, dict):
                raise InstanceStatePreflightError(
                    "scalar roll-forward deployment receipt is invalid"
                )
            else:
                receipt = dict(receipt_value)

            if (
                receipt.get("deployment_nonce") != proof.nonce
                or receipt.get("channel_id") != channel
            ):
                raise InstanceStatePreflightError(
                    "scalar roll-forward deployment receipt changed"
                )
            if receipt.get("status") == "merged":
                if not _scalar_roll_forward_receipt_matches_registry(
                    receipt, current
                ):
                    raise RegistryError(
                        "committed scalar roll-forward receipt is inconsistent"
                    )
                merged = current
            elif receipt.get("status") == "prepared":
                session_path = runtime.registry.scalar_rollback_session_path
                if session_path.is_file():
                    if (
                        hashlib.sha256(session_path.read_bytes()).hexdigest()
                        != receipt.get("session_sha256")
                        or not _scalar_roll_forward_receipt_matches_registry(
                            receipt, current
                        )
                    ):
                        raise RegistryError(
                            "prepared scalar roll-forward receipt is inconsistent"
                        )
                    merged = runtime.merge_previous_scalar_image(legacy_path)
                else:
                    committed_receipt = receipt | {"status": "merged"}
                    if not _scalar_roll_forward_receipt_matches_registry(
                        committed_receipt, current
                    ):
                        raise RegistryError(
                            "prepared scalar roll-forward cannot recover its merge"
                        )
                    merged = current
            else:
                raise InstanceStatePreflightError(
                    "scalar roll-forward deployment receipt status is invalid"
                )

            committed_receipt = receipt | {"status": "merged"}
            if not _scalar_roll_forward_receipt_matches_registry(
                committed_receipt, merged
            ):
                raise RegistryError(
                    "scalar roll-forward commit does not match its receipt"
                )
            if receipt.get("status") != "merged":
                _write_scalar_roll_forward_receipt(
                    ownership_root,
                    lease,
                    committed_receipt,
                )
    print(
        json.dumps(
            {
                "registry_revision": merged.revision,
                "scalar_roll_forward": "merged",
            },
            sort_keys=True,
        )
    )
    return 0


_DEPLOYMENT_FENCE_SCHEMA = "agentic-pkm.instance-state-deployment-fence.v1"
_LEGACY_INVENTORY_SCHEMA = "agentic-pkm.legacy-owner-inventory.v1"
_LEGACY_INVENTORY_SOURCE_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_LEGACY_OWNER_IDENTITY_RE = re.compile(r"^(?:inode:[0-9]+:[0-9]+|path:/.*)$")
_MVR05_OWNER_INVENTORY_VISIBILITY_TIMEOUT_SECONDS = 1.0
_MVR05_OWNER_INVENTORY_VISIBILITY_RETRY_SECONDS = 0.05
_MVR05_QUIESCENCE_INVENTORY_VISIBILITY_TIMEOUT_SECONDS = 1.0
_MVR05_QUIESCENCE_INVENTORY_VISIBILITY_RETRY_SECONDS = 0.05
_DEPLOYMENT_LEASE_SCHEMA = "agentic-pkm.host-deployment-lease.v3"
_DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA = (
    "agentic-pkm.host-deployment-compatibility-block.v1"
)
_QUIESCENCE_INVENTORY_SCHEMA = "agentic-pkm.host-deployment-quiescence.v2"
_CONTROLLER_START_TOKEN_RE = re.compile(r"^(?:linux|darwin):[0-9a-f]{64}$")


def _deployment_fence_path(host_global_root: Path, channel: str) -> Path:
    return Path(host_global_root) / f"deployment-{channel}-restart-fence.json"


def _deployment_lease_path(host_global_root: Path) -> Path:
    return _deployment_public_root(host_global_root) / "deployment-host-global-lease.json"


def _legacy_deployment_lease_path(host_global_root: Path) -> Path:
    return Path(host_global_root) / "deployment-host-global-lease.json"


def _any_deployment_lease_exists(host_global_root: Path) -> bool:
    return _deployment_lease_path(
        host_global_root
    ).exists() or _legacy_deployment_lease_path(host_global_root).exists()


def _read_deployment_quiescence_inventory(
    inventory_file: Path,
) -> tuple[bytes, dict[str, object]]:
    """Read a bind-mounted quiescence inventory after its publication converges.

    The host producer publishes the inventory atomically, but Docker/Colima can
    briefly expose the destination while the replacement is still propagating
    into the container mount. Retry only parse failures; schema and authority
    validation remain fail-closed in the caller once a complete JSON document
    is visible.
    """

    deadline = time.monotonic() + _MVR05_QUIESCENCE_INVENTORY_VISIBILITY_TIMEOUT_SECONDS
    while True:
        try:
            inventory_bytes = inventory_file.read_bytes()
            inventory = json.loads(inventory_bytes)
            if not isinstance(inventory, dict):
                raise ValueError
            return inventory_bytes, inventory
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(_MVR05_QUIESCENCE_INVENTORY_VISIBILITY_RETRY_SECONDS)


def _deployment_public_root(host_global_root: Path) -> Path:
    return Path(host_global_root) / "deployment-public"


def _ensure_deployment_public_root(host_global_root: Path) -> Path:
    root = _deployment_public_root(host_global_root)
    root.mkdir(mode=0o700, exist_ok=True)
    metadata = root.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
        raise InstanceStatePreflightError("public deployment control directory is unsafe")
    os.chmod(root, 0o700)
    runtime_lock = _scalar_rollback_runtime_lock_path(host_global_root)
    descriptor = os.open(
        runtime_lock,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise InstanceStatePreflightError(
                "scalar rollback runtime admission lock is unsafe"
            )
        os.fchmod(descriptor, 0o600)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return root


def _scalar_rollback_runtime_lock_path(host_global_root: Path) -> Path:
    return _deployment_public_root(host_global_root) / "scalar-rollback-runtime.lock"


@contextmanager
def _scalar_rollback_runtime_quiescent(host_global_root: Path) -> Iterator[None]:
    """Exclude every old API admitted before the public deployment lease."""

    runtime_lock = _scalar_rollback_runtime_lock_path(host_global_root)
    descriptor = os.open(
        runtime_lock,
        os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
    )
    with os.fdopen(descriptor, "a+b", closefd=True) as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise InstanceStatePreflightError(
                "scalar rollback runtime is still admitted"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _assert_mount_root(path: Path, label: str) -> Path:
    root = Path(path).expanduser().resolve(strict=False)
    if not root.is_dir():
        raise InstanceStatePreflightError(f"{label} mount is missing")
    metadata = root.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
        raise InstanceStatePreflightError(f"{label} mount ownership is unsafe")
    return root


def _write_private_json(path: Path, payload: dict[str, object]) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", closefd=True) as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _replace_private_json(path: Path, payload: dict[str, object]) -> None:
    """Atomically replace an established private JSON authority artifact."""

    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o777 != 0o600
    ):
        raise InstanceStatePreflightError("private deployment authority file is unsafe")
    encoded = (
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _read_deployment_lease(host_global_root: Path) -> dict[str, object]:
    path = _deployment_lease_path(host_global_root)
    try:
        metadata = path.lstat()
        payload = json.loads(path.read_text(encoding="utf-8"))
        controller = payload.get("controller")
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o777 != 0o600
            or not isinstance(payload, dict)
            or payload.get("schema") != _DEPLOYMENT_LEASE_SCHEMA
            or payload.get("phase") not in {"claimed", "proved", "cleanup"}
            or not isinstance(payload.get("channel_id"), str)
            or not isinstance(payload.get("nonce"), str)
            or not isinstance(payload.get("legacy_path"), str)
            or not isinstance(controller, dict)
            or not isinstance(controller.get("pid"), int)
            or _CONTROLLER_START_TOKEN_RE.fullmatch(
                str(controller.get("start_token") or "")
            )
            is None
        ):
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError(
            "valid host-global deployment lease is required"
        ) from exc


def _read_legacy_deployment_lease(
    host_global_root: Path,
) -> dict[str, object]:
    path = _legacy_deployment_lease_path(host_global_root)
    try:
        metadata = path.lstat()
        payload = json.loads(path.read_text(encoding="utf-8"))
        controller = payload.get("controller")
        schema = payload.get("schema")
        is_legacy = schema == "agentic-pkm.host-deployment-lease.v2"
        is_compatibility_block = (
            schema == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
        )
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o777 != 0o600
            or not isinstance(payload, dict)
            or not (is_legacy or is_compatibility_block)
            or payload.get("phase")
            not in (
                {"claimed", "proved"}
                if is_legacy
                else {"claimed", "proved", "cleanup"}
            )
            or not isinstance(payload.get("channel_id"), str)
            or not isinstance(payload.get("nonce"), str)
            or not isinstance(controller, dict)
            or not isinstance(controller.get("pid"), int)
            or _CONTROLLER_START_TOKEN_RE.fullmatch(
                str(controller.get("start_token") or "")
            )
            is None
            or (
                is_compatibility_block
                and (
                    not isinstance(
                        payload.get("compatibility_v3_nonce"), str
                    )
                    or payload.get("compatibility_v3_nonce")
                    != payload.get("nonce")
                    or not isinstance(payload.get("legacy_path"), str)
                )
            )
        ):
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError(
            "valid legacy host-global deployment lease is required"
        ) from exc


def _compatibility_block_payload(
    lease: Mapping[str, object],
) -> dict[str, object]:
    payload = {
        "schema": _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA,
        "channel_id": lease["channel_id"],
        "nonce": lease["nonce"],
        "compatibility_v3_nonce": lease["nonce"],
        "phase": lease["phase"],
        "controller": lease["controller"],
        "legacy_path": lease["legacy_path"],
    }
    for key in (
        "diagnostic_fingerprint",
        "inventory_digest",
        "all_consumers_stopped",
        "owner_receipt_digest",
        "scalar_roll_forward",
        "result",
        "controller_namespace_digest",
        "dormant_ownership_preparation",
        "native_execution_context",
    ):
        if key in lease:
            payload[key] = lease[key]
    return payload


def _require_matching_compatibility_block(
    host_global_root: Path,
    lease: Mapping[str, object] | None = None,
    *,
    reconcile_from_previous_phase: bool = False,
    reconcile_dead_claim_controller: bool = False,
) -> dict[str, object]:
    _require_completed_dormant_ownership_preparation(host_global_root)
    current = (
        _read_deployment_lease(host_global_root)
        if lease is None
        else dict(lease)
    )
    root_authority = _read_legacy_deployment_lease(host_global_root)
    expected = _compatibility_block_payload(current)
    if (
        root_authority != expected
        and reconcile_dead_claim_controller
        and root_authority.get("schema")
        == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
        and root_authority.get("phase") == expected.get("phase") == "claimed"
        and all(
            root_authority.get(key) == expected.get(key)
            for key in (
                "channel_id",
                "nonce",
                "compatibility_v3_nonce",
                "legacy_path",
            )
        )
        and root_authority.get("controller") != expected.get("controller")
        and _same_optional_scalar_roll_forward_receipt(
            root_authority,
            expected,
        )
        and not _controller_identity_is_live(root_authority.get("controller"))
    ):
        # A successor may have adopted the public claim and then died while
        # replacing the channel fence, before the final root-block refresh.
        # The shared nonce binds both private artifacts to that same claim.
        _replace_private_json(
            _legacy_deployment_lease_path(host_global_root),
            expected,
        )
        root_authority = expected
    if (
        root_authority != expected
        and reconcile_from_previous_phase
        and root_authority.get("schema")
        == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
        and root_authority.get("phase") == "proved"
        and expected.get("phase") == "claimed"
        and all(
            root_authority.get(key) == expected.get(key)
            for key in (
                "channel_id",
                "nonce",
                "compatibility_v3_nonce",
                "legacy_path",
                "scalar_roll_forward",
            )
        )
        and isinstance(expected.get("scalar_roll_forward"), dict)
        and root_authority.get("controller") != expected.get("controller")
        and not _controller_identity_is_live(
            root_authority.get("controller")
        )
    ):
        # A dead successor may have published the receipt-bound claimed lease
        # before renewing the fence and root blocker. The proved predecessor,
        # shared nonce, path, and exact scalar receipt authenticate this one
        # backward phase transition without opening general phase rollback.
        _replace_private_json(
            _legacy_deployment_lease_path(host_global_root),
            expected,
        )
        root_authority = expected
    if (
        root_authority != expected
        and reconcile_from_previous_phase
        and root_authority.get("schema")
        == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
        and all(
            root_authority.get(key) == expected.get(key)
            for key in (
                "channel_id",
                "nonce",
                "compatibility_v3_nonce",
                "controller",
                "legacy_path",
            )
        )
        and (
            (
                (
                    (root_authority.get("phase"), expected.get("phase"))
                    in {("claimed", "proved"), ("proved", "cleanup")}
                    or (
                        root_authority.get("phase")
                        == expected.get("phase")
                        and root_authority.get("owner_receipt_digest") is None
                        and expected.get("owner_receipt_digest") is not None
                    )
                )
                and _same_optional_scalar_roll_forward_receipt(
                    root_authority,
                    expected,
                )
            )
            or (
                    root_authority.get("phase") == expected.get("phase") == "proved"
                    and _scalar_roll_forward_receipt_can_advance(
                        (
                            root_authority["scalar_roll_forward"]
                            if "scalar_roll_forward" in root_authority
                            else _MISSING_SCALAR_ROLL_FORWARD_RECEIPT
                        ),
                        (
                            expected["scalar_roll_forward"]
                            if "scalar_roll_forward" in expected
                            else _MISSING_SCALAR_ROLL_FORWARD_RECEIPT
                        ),
                    )
            )
        )
    ):
        _replace_private_json(
            _legacy_deployment_lease_path(host_global_root),
            expected,
        )
        root_authority = expected
    if root_authority != expected:
        raise InstanceStatePreflightError(
            "root deployment compatibility block does not match the public lease"
        )
    return root_authority


def _controller_identity_is_live(controller: object) -> bool:
    if not isinstance(controller, dict):
        return False
    try:
        pid = int(controller["pid"])
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (KeyError, PermissionError, TypeError, ValueError) as exc:
        raise InstanceStatePreflightError(
            "existing deployment controller identity cannot be verified"
        ) from exc
    try:
        inventory = importlib.import_module(
            "scripts.instance_state_writer_inventory"
        )
        return inventory.controller_token(pid) == str(controller["start_token"])
    except (OSError, RuntimeError) as exc:
        raise InstanceStatePreflightError(
            "existing deployment controller identity cannot be verified"
        ) from exc


def _read_deployment_fence(host_global_root: Path, channel: str) -> dict[str, object]:
    path = _deployment_fence_path(host_global_root, channel)
    try:
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o777 != 0o600
        ):
            raise ValueError
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema") != _DEPLOYMENT_FENCE_SCHEMA
            or payload.get("channel_id") != channel
        ):
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError("valid channel restart fence is required") from exc


def _begin_instance_state_deployment(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    legacy_path: Path,
    controller_pid: int,
    controller_start_token: str,
    native_execution_context: dict[str, object] | None = None,
) -> dict[str, object]:
    """Install the restart fence before any legacy writer is stopped."""

    # Owner-authorized source-only #5937 integration: refuse a pending TEST
    # reservation before ordinary setup or takeover can erase its safety state.
    from app.instance.legacy_owner_recovery import require_native_begin_context
    with _deployment_admission_locked(
        host_global_root, timeout_s=DEPLOYMENT_BEGIN_ADMISSION_TIMEOUT_S
    ):
        _require_completed_dormant_ownership_preparation(host_global_root)
        if native_execution_context is not None:
            from app.instance.legacy_owner_recovery import require_test_native_context
            context = require_test_native_context(native_execution_context)
            if (channel != "test" or context["instance_state_root"] != str(instance_state_root)
                or context["host_global_root"] != str(host_global_root)
                or context["controller_pid"] != controller_pid
                or context["controller_start_token"] != controller_start_token):
                raise InstanceStatePreflightError("TEST native context changed")
        require_native_begin_context(host_global_root, native_execution_context)
    state_mount = _assert_mount_root(instance_state_root, "instance-state")
    ownership_root = _assert_mount_root(host_global_root, "host-global")
    if controller_pid <= 0 or _CONTROLLER_START_TOKEN_RE.fullmatch(controller_start_token) is None:
        raise InstanceStatePreflightError("valid deployment controller identity is required")
    os.chmod(ownership_root, 0o700)
    _ensure_deployment_public_root(ownership_root)
    layout = InstanceStateLayout.for_channel(state_mount, channel)
    layout.ensure()
    source = Path(legacy_path).expanduser().resolve(strict=False)
    diagnostic_fingerprint: str | None = None
    if source.is_file():
        diagnostic_fingerprint = LegacyRegistryFinalExport(
            layout
        ).capture_diagnostic_snapshot(source).fingerprint
    lease_path = _deployment_lease_path(ownership_root)
    controller: dict[str, object] = {
        "pid": controller_pid,
        "start_token": controller_start_token,
    }
    with _deployment_admission_locked(
        ownership_root, timeout_s=DEPLOYMENT_BEGIN_ADMISSION_TIMEOUT_S
    ):
        _require_completed_dormant_ownership_preparation(ownership_root)
        if native_execution_context is not None:
            require_test_native_context(native_execution_context)
        require_native_begin_context(ownership_root, native_execution_context, retire_inventory=True)
        root_lease_path = _legacy_deployment_lease_path(ownership_root)
        root_authority = (
            _read_legacy_deployment_lease(ownership_root)
            if root_lease_path.exists()
            else None
        )
        existing_lease: dict[str, object] | None = None
        if lease_path.exists():
            existing_lease = _read_deployment_lease(ownership_root)
            if existing_lease.get("phase") == "cleanup":
                _complete_instance_state_deployment_cleanup(ownership_root)
                existing_lease = None
                root_authority = None
                if native_execution_context is not None:
                    require_test_native_context(native_execution_context)
                    require_native_begin_context(ownership_root, native_execution_context, retire_inventory=True)
            elif (
                root_authority is not None
                and root_authority.get("schema")
                == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
            ):
                _require_matching_compatibility_block(
                    ownership_root,
                    existing_lease,
                    reconcile_from_previous_phase=True,
                    reconcile_dead_claim_controller=True,
                )
        compatibility_resume = (
            root_authority is not None
            and root_authority.get("schema")
            == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
            and existing_lease is None
        )
        legacy_lease = (
            root_authority
            if root_authority is not None
            and root_authority.get("schema")
            == "agentic-pkm.host-deployment-lease.v2"
            else None
        )
        if compatibility_resume:
            if root_authority is None:
                raise AssertionError
            if (
                root_authority.get("phase") == "claimed"
                and "scalar_roll_forward" in root_authority
            ):
                raise InstanceStatePreflightError(
                    "root-only deployment claim cannot carry scalar recovery authority"
                )
            if root_authority.get("phase") == "cleanup":
                _complete_instance_state_deployment_cleanup(ownership_root)
                root_authority = None
                compatibility_resume = False
                if native_execution_context is not None:
                    require_test_native_context(native_execution_context)
                    require_native_begin_context(ownership_root, native_execution_context, retire_inventory=True)
            elif (
                root_authority.get("phase") != "claimed"
                or root_authority.get("channel_id") != channel
                or root_authority.get("legacy_path") != str(source)
            ):
                raise InstanceStatePreflightError(
                    "incomplete deployment compatibility block targets another claim"
                )
            elif root_authority.get("controller") != controller:
                if _controller_identity_is_live(root_authority.get("controller")):
                    raise InstanceStatePreflightError(
                        "deployment compatibility block controller is active"
                    )
                # The root blocker is the first durable write in a new v3
                # claim. If the controller dies before publishing the public
                # lease, adopt that authenticated claim in place: preserve its
                # nonce and continuously occupy the shipped v2 O_EXCL path.
                root_authority = dict(root_authority) | {
                    "controller": controller,
                }
                _replace_private_json(root_lease_path, root_authority)
        if legacy_lease is not None:
            if (
                legacy_lease.get("phase") != "claimed"
                or legacy_lease.get("channel_id") != channel
            ):
                raise InstanceStatePreflightError(
                    "legacy host-global deployment lease requires its original recovery path"
                )
            if _controller_identity_is_live(legacy_lease.get("controller")):
                raise InstanceStatePreflightError(
                    "legacy host-global deployment controller is active"
                )
        scalar_receipt_resume: dict[str, object] | None = None
        if existing_lease is not None:
            receipt_value = existing_lease.get("scalar_roll_forward")
            if "scalar_roll_forward" in existing_lease:
                if not (
                    existing_lease.get("phase") in {"claimed", "proved"}
                    and isinstance(receipt_value, dict)
                    and receipt_value.get("deployment_nonce")
                    == existing_lease.get("nonce")
                    and receipt_value.get("channel_id") == channel
                    and _scalar_roll_forward_receipt_can_resume(
                        receipt_value,
                        VaultRegistryStore(layout.registry_path).load(),
                    )
                ):
                    raise InstanceStatePreflightError(
                        "scalar deployment recovery receipt is invalid"
                    )
                scalar_receipt_resume = dict(receipt_value)
            if (
                existing_lease.get("phase") == "proved"
                and existing_lease.get("controller") == controller
                and scalar_receipt_resume is not None
            ):
                raise InstanceStatePreflightError(
                    "proved scalar deployment requires a successor controller"
                )
            if (
                existing_lease.get("phase") != "claimed"
                and scalar_receipt_resume is None
            ) or (
                existing_lease.get("channel_id") != channel
                or existing_lease.get("legacy_path") != str(source)
            ):
                raise InstanceStatePreflightError(
                    "another host-global deployment lease is active"
                )
            if (
                existing_lease.get("phase") == "claimed"
                and existing_lease.get("controller") == controller
            ):
                existing_fence_path = _deployment_fence_path(
                    ownership_root, channel
                )
                if existing_fence_path.exists():
                    existing_fence = _read_deployment_fence(
                        ownership_root, channel
                    )
                    if existing_fence.get("legacy_path") != str(source):
                        raise InstanceStatePreflightError(
                            "existing restart fence does not match the deployment lease"
                        )
                    if (
                        existing_fence.get("deployment_nonce")
                        == existing_lease.get("nonce")
                        and existing_fence.get("controller") == controller
                    ):
                        compatibility = _compatibility_block_payload(
                            existing_lease
                        )
                        if root_lease_path.exists():
                            _replace_private_json(
                                root_lease_path, compatibility
                            )
                        else:
                            _write_private_json(
                                root_lease_path, compatibility
                            )
                        return existing_fence
            elif (
                existing_lease.get("controller") != controller
                and _controller_identity_is_live(
                    existing_lease.get("controller")
                )
            ):
                raise InstanceStatePreflightError(
                    "another host-global deployment controller is active"
                )
            if existing_lease.get("controller") != controller:
                fence_path = _deployment_fence_path(ownership_root, channel)
                if not fence_path.exists() and scalar_receipt_resume is not None:
                    raise InstanceStatePreflightError(
                        "resumed scalar deployment requires its restart fence"
                    )
                if fence_path.exists():
                    existing_fence = _read_deployment_fence(
                        ownership_root, channel
                    )
                    fence_matches_existing = (
                        existing_fence.get("deployment_nonce")
                        == existing_lease.get("nonce")
                        and existing_fence.get("controller")
                        == existing_lease.get("controller")
                    )
                    fence_matches_legacy = (
                        legacy_lease is not None
                        and existing_fence.get("deployment_nonce")
                        == legacy_lease.get("nonce")
                        and existing_fence.get("controller")
                        == legacy_lease.get("controller")
                    )
                    fence_controller = existing_fence.get("controller")
                    fence_matches_scalar_predecessor = (
                        scalar_receipt_resume is not None
                        and isinstance(fence_controller, dict)
                        and existing_fence.get("deployment_nonce")
                        == existing_lease.get("nonce")
                        and not _controller_identity_is_live(
                            fence_controller
                        )
                    )
                    if (
                        not (
                            fence_matches_existing
                            or fence_matches_legacy
                            or fence_matches_scalar_predecessor
                        )
                        or existing_fence.get("legacy_path") != str(source)
                    ):
                        raise InstanceStatePreflightError(
                            "existing restart fence does not match the deployment lease"
                        )
        fence_path = _deployment_fence_path(ownership_root, channel)
        if (
            legacy_lease is not None
            and existing_lease is None
            and fence_path.exists()
        ):
            legacy_fence = _read_deployment_fence(
                ownership_root, channel
            )
            if (
                legacy_fence.get("deployment_nonce")
                != legacy_lease.get("nonce")
                or legacy_fence.get("controller")
                != legacy_lease.get("controller")
                or legacy_fence.get("legacy_path") != str(source)
            ):
                raise InstanceStatePreflightError(
                    "legacy restart fence does not match its deployment lease"
                )
        if (
            not lease_path.exists()
            and root_authority is None
            and fence_path.exists()
        ):
            raise InstanceStatePreflightError(
                "channel restart fence exists without its host-global lease"
            )
        nonce = (
            str(existing_lease["nonce"])
            if existing_lease is not None
            else (
                str(root_authority["nonce"])
                if compatibility_resume and root_authority is not None
                else uuid4().hex
            )
        )
        lease: dict[str, object] = {
            "schema": _DEPLOYMENT_LEASE_SCHEMA,
            "channel_id": channel,
            "nonce": nonce,
            "phase": "claimed",
            "controller": controller,
            "legacy_path": str(source),
            "diagnostic_fingerprint": diagnostic_fingerprint,
        }
        if scalar_receipt_resume is not None:
            lease["scalar_roll_forward"] = scalar_receipt_resume
        if native_execution_context is not None:
            lease["native_execution_context"] = native_execution_context
        payload: dict[str, object] = {
            "schema": _DEPLOYMENT_FENCE_SCHEMA,
            "channel_id": channel,
            "deployment_nonce": nonce,
            "controller": controller,
            "legacy_path": str(source),
            "diagnostic_fingerprint": diagnostic_fingerprint,
        }
        compatibility = _compatibility_block_payload(lease)
        if native_execution_context is not None:
            payload["native_execution_context"] = native_execution_context
        if not root_lease_path.exists():
            _write_private_json(root_lease_path, compatibility)
        if lease_path.exists():
            _replace_private_json(lease_path, lease)
        else:
            _write_private_json(lease_path, lease)
        if fence_path.exists():
            _replace_private_json(fence_path, payload)
        else:
            _write_private_json(fence_path, payload)
        _replace_private_json(root_lease_path, compatibility)
        return payload


def _require_completed_dormant_ownership_preparation(host_global_root: Path) -> None:
    from app.instance.legacy_owner_recovery import require_completed_preparation
    require_completed_preparation(Path(host_global_root))


def _bind_test_owner_proof(
    *, channel: str, instance_state_root: Path, host_global_root: Path,
    owner_receipt_path: Path, expected_owner_receipt_sha256: str,
    quiescence_proof_path: Path,
) -> dict[str, object]:
    from app.instance.legacy_owner_recovery import (
        _capture_geometry, _private_directory, require_native_window, require_test_controller,
    )
    if channel != "test":
        raise InstanceStatePreflightError("TEST owner proof binding refused")
    for root in (instance_state_root, host_global_root):
        _capture_geometry(root)
        _private_directory(root)
    if (owner_receipt_path != host_global_root / "legacy-owner-inventory.json"
        or quiescence_proof_path != host_global_root / "deployment-quiescence-proof.json"):
        raise InstanceStatePreflightError("TEST owner proof binding refused")
    layout = InstanceStateLayout.for_channel(instance_state_root, channel)
    layout.require_existing()
    with _deployment_admission_locked(host_global_root), _producer_transition_locked(layout):
        _require_completed_dormant_ownership_preparation(host_global_root)
        proof = _load_deployment_quiescence_proof(quiescence_proof_path)
        if proof.native_execution_context != require_native_window(host_global_root, required=True):
            raise InstanceStatePreflightError("TEST native context changed")
        require_test_controller(proof, (instance_state_root, host_global_root))
        proof.require_valid(channel_id="test")
        inventory = _read_deployment_quiescence_inventory(
            host_global_root / "deployment-quiescence-inventory.json")[1]
        if inventory.get("controller_namespace_digest") != proof.controller_namespace_digest:
            raise InstanceStatePreflightError("TEST controller namespace changed")
        owners = _load_legacy_owner_inventory_payload(owner_receipt_path,
            expected_sha256=expected_owner_receipt_sha256)
        rows = owners.get("owners")
        if (not isinstance(rows, list) or len(rows) != 1
            or any(not isinstance(row, dict) or row.get("channel_id") != "test" for row in rows)):
            raise InstanceStatePreflightError("TEST owner proof binding refused")
        bound = _bind_legacy_owner_inventory_to_proof(inventory_path=owner_receipt_path,
            quiescence_proof=proof, channel=channel, host_global_root=host_global_root,
            expected_sha256=expected_owner_receipt_sha256)
        bound.require_canonical_authority(channel_id="test", host_global_root=host_global_root,
            owner_receipt_path=owner_receipt_path)
        return {"channel": "test", "bound": True, "activation": "inactive_fenced",
            "owner_receipt_sha256": hashlib.sha256(owner_receipt_path.read_bytes()).hexdigest()}


def _prove_instance_state_quiescence(
    *, channel: str, host_global_root: Path, inventory_path: Path
) -> DeploymentQuiescenceProof:
    # Serialize from the first safety read through the last publication write.
    from app.instance.legacy_owner_recovery import native_operation_refusal
    with native_operation_refusal(host_global_root) as observe_native, _deployment_admission_locked(host_global_root):
        observe_native()
        _require_completed_dormant_ownership_preparation(host_global_root)
        return _prove_instance_state_quiescence_locked(
            channel=channel, host_global_root=host_global_root, inventory_path=inventory_path,
        )


def _prove_instance_state_quiescence_locked(
    *, channel: str, host_global_root: Path, inventory_path: Path
) -> DeploymentQuiescenceProof:
    """Bind two-pass all-domain stopped inventory evidence to the host lease."""
    root = _assert_mount_root(host_global_root, "host-global")
    lease_path = _deployment_lease_path(root)
    try:
        lease = _read_deployment_lease(root)
        _require_matching_compatibility_block(
            root,
            lease,
            reconcile_from_previous_phase=True,
        )
        inventory_file = Path(inventory_path)
        inventory_metadata = inventory_file.lstat()
        if (
            not stat.S_ISREG(inventory_metadata.st_mode)
            or inventory_metadata.st_uid != os.geteuid()
            or inventory_metadata.st_mode & 0o777 != 0o600
        ):
            raise ValueError
        inventory_bytes, inventory = _read_deployment_quiescence_inventory(
            inventory_file
        )
        if lease.get("native_execution_context") is not None and (
            inventory.get("native_execution_context") != lease["native_execution_context"]
            or inventory.get("deployment_nonce") != lease.get("nonce")
        ):
            from app.instance.legacy_owner_recovery import _test_refusal
            raise _test_refusal()
        if inventory.get("native_execution_context") != lease.get("native_execution_context"):
            raise ValueError
        domains = inventory.get("domains")
        controller = lease.get("controller")
        inventory_controller = inventory.get("controller")
        empty_domains: dict[str, list[object]] = {
            domain: [] for domain in ("dev", "native", "prod", "test")
        }
        empty_digest = hashlib.sha256(
            json.dumps(empty_domains, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        digest = hashlib.sha256(inventory_bytes).hexdigest()
        if (
            lease.get("channel_id") != channel
            or lease.get("phase") not in {"claimed", "proved"}
            or not isinstance(lease.get("nonce"), str)
            or not isinstance(controller, dict)
            or not isinstance(controller.get("pid"), int)
            or _CONTROLLER_START_TOKEN_RE.fullmatch(
                str(controller.get("start_token") or "")
            )
            is None
            or inventory.get("schema") != _QUIESCENCE_INVENTORY_SCHEMA
            or inventory.get("inventory_complete") is not True
            or inventory.get("all_consumers_stopped") is not True
            or inventory.get("probe_count") != 2
            or inventory_controller != controller
            or domains != empty_domains
            or inventory.get("snapshot_digests") != [empty_digest, empty_digest]
            or (
                lease.get("phase") == "proved"
                and (
                    lease.get("inventory_digest") != digest
                    or lease.get("all_consumers_stopped") is not True
                )
            )
        ):
            raise ValueError
        claim_identity = {
            key: lease.get(key)
            for key in ("channel_id", "nonce", "controller", "legacy_path", "native_execution_context")
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError("complete two-pass host-wide quiescence inventory is required") from exc
    with _scalar_rollback_runtime_quiescent(root):
        lease = _read_deployment_lease(root)
        _require_matching_compatibility_block(
            root,
            lease,
            reconcile_from_previous_phase=True,
        )
        if (
            any(
                lease.get(key) != value
                for key, value in claim_identity.items()
            )
            or lease.get("phase") not in {"claimed", "proved"}
            or (
                lease.get("phase") == "proved"
                and lease.get("inventory_digest") != digest
            )
        ):
            raise InstanceStatePreflightError(
                "deployment lease changed before quiescence proof"
            )
        lease |= {
            "phase": "proved",
            "inventory_digest": digest,
            "all_consumers_stopped": True,
        }
        namespace = inventory.get("controller_namespace_digest")
        if namespace is not None:
            if not isinstance(namespace, str) or re.fullmatch(r"[0-9a-f]{64}", namespace) is None:
                raise InstanceStatePreflightError("controller namespace evidence is invalid")
            lease["controller_namespace_digest"] = namespace
        from app.instance.legacy_owner_recovery import require_native_window
        require_native_window(root)
        _replace_private_json(lease_path, lease)
        require_native_window(root)
        _replace_private_json(
            _legacy_deployment_lease_path(root),
            _compatibility_block_payload(lease),
        )
        proof_path = root / "deployment-quiescence-proof.json"
        controller = lease["controller"]
        if not isinstance(controller, dict):
            raise InstanceStatePreflightError(
                "valid deployment controller identity is required"
            )
        proof_payload: dict[str, object] = {
            "channel_id": channel,
            "nonce": str(lease["nonce"]),
            "inventory_digest": digest,
            "lease_path": str(lease_path),
            "controller": controller,
        }
        if namespace is not None:
            proof_payload["controller_namespace_digest"] = namespace
        if lease.get("native_execution_context") is not None:
            proof_payload["native_execution_context"] = lease["native_execution_context"]
        if proof_path.exists():
            require_native_window(root)
            _replace_private_json(proof_path, proof_payload)
        else:
            require_native_window(root)
            _write_private_json(proof_path, proof_payload)
    native_context = lease.get("native_execution_context")
    if native_context is not None and not isinstance(native_context, dict):
        raise InstanceStatePreflightError("TEST native context is invalid")
    return DeploymentQuiescenceProof(
        channel,
        str(lease["nonce"]),
        digest,
        lease_path,
        int(controller["pid"]),
        str(controller["start_token"]),
        controller_namespace_digest=namespace,
        native_execution_context=native_context,
    )


def _canonical_json_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _legacy_owner_receipt_digest(payload: Mapping[str, object]) -> str:
    return _canonical_json_digest(
        {key: value for key, value in payload.items() if key != "receipt_digest"}
    )


def _read_legacy_owner_inventory_bytes(
    inventory: Path,
    *,
    expected_sha256: str | None,
) -> bytes:
    """Read an owner receipt, waiting only for its producer-proven bytes.

    Docker/Colima may briefly project the old file after the host producer has
    atomically published the new receipt. A syntactically valid stale receipt
    cannot be accepted: only the exact digest calculated by that producer may
    pass this visibility barrier. A missing/unreadable receipt and a timeout
    remain ordinary fail-closed preflight failures.
    """

    if expected_sha256 is None:
        deadline = time.monotonic() + _MVR05_OWNER_INVENTORY_VISIBILITY_TIMEOUT_SECONDS
        while True:
            try:
                payload = inventory.read_bytes()
                json.loads(payload)
                return payload
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_MVR05_OWNER_INVENTORY_VISIBILITY_RETRY_SECONDS)
    if _LEGACY_INVENTORY_SOURCE_DIGEST_RE.fullmatch(expected_sha256) is None:
        raise InstanceStatePreflightError(
            "expected legacy-owner inventory digest is invalid"
        )

    deadline = time.monotonic() + _MVR05_OWNER_INVENTORY_VISIBILITY_TIMEOUT_SECONDS
    while True:
        payload = inventory.read_bytes()
        if hashlib.sha256(payload).hexdigest() == expected_sha256:
            return payload
        if time.monotonic() >= deadline:
            raise InstanceStatePreflightError(
                "legacy-owner inventory did not converge to the expected deployed digest"
            )
        time.sleep(_MVR05_OWNER_INVENTORY_VISIBILITY_RETRY_SECONDS)


def _load_legacy_owner_inventory_payload(
    inventory_path: Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, object]:
    try:
        inventory = Path(inventory_path)
        metadata = inventory.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o777 != 0o600
        ):
            raise ValueError
        payload = json.loads(
            _read_legacy_owner_inventory_bytes(
                inventory,
                expected_sha256=expected_sha256,
            )
        )
        if not isinstance(payload, dict):
            raise ValueError
        source_evidence = payload.get("source_evidence")
        owners = payload.get("owners")
        if (
            payload.get("schema") != _LEGACY_INVENTORY_SCHEMA
            or payload.get("inventory_complete") is not True
            or payload.get("writers_drained") is not True
            or payload.get("source_probe_count") != 2
            or payload.get("validated_after_quiescence") is not True
            or not isinstance(source_evidence, dict)
            or not isinstance(owners, list)
            or source_evidence.get("owners") != owners
            or not isinstance(source_evidence.get("docker"), list)
            or not isinstance(source_evidence.get("config"), list)
            or not isinstance(source_evidence.get("owner_identities"), list)
            or (
                "retired_owner_identities" in source_evidence
                and not isinstance(source_evidence.get("retired_owner_identities"), list)
            )
            or any(
                not isinstance(item, str)
                or (
                    item != "docker:empty"
                    and _LEGACY_INVENTORY_SOURCE_DIGEST_RE.fullmatch(item) is None
                )
                for item in source_evidence["docker"]
            )
            or any(
                not isinstance(item, str)
                or _LEGACY_INVENTORY_SOURCE_DIGEST_RE.fullmatch(item) is None
                for item in source_evidence["config"]
            )
            or payload.get("source_digest") != _canonical_json_digest(source_evidence)
        ):
            raise ValueError
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError(
            "complete drained legacy-owner inventory is required"
        ) from exc
    return payload


def _legacy_owner_identity_evidence(
    payload: Mapping[str, object],
) -> dict[tuple[str, str], tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """Validate the host-produced physical identity carried by a private receipt.

    The caller may be in a mount namespace where the recorded roots cannot be
    stat'ed.  Root strings are therefore correlation fields only; all physical
    identity comes from the digest-bound producer evidence below.
    """

    source_evidence = payload.get("source_evidence")
    owners = payload.get("owners")
    if not isinstance(source_evidence, dict) or not isinstance(owners, list):
        raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
    rows = source_evidence.get("owner_identities")
    if not isinstance(rows, list) or len(rows) != len(owners):
        raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
    evidence: dict[tuple[str, str], tuple[str, tuple[str, ...], tuple[str, ...]]] = {}
    for owner, row in zip(owners, rows, strict=True):
        if not isinstance(owner, dict) or not isinstance(row, dict):
            raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
        channel = str(owner.get("channel_id") or "").strip()
        root = str(owner.get("root") or "").strip()
        identity = str(row.get("identity") or "").strip()
        ancestors = row.get("ancestor_identities")
        legacy_ancestors = row.get("legacy_ancestor_identities", [])
        if (
            not channel
            or not root
            or not Path(root).is_absolute()
            or row.get("channel_id") != channel
            or row.get("root") != root
            or _LEGACY_OWNER_IDENTITY_RE.fullmatch(identity) is None
            or not isinstance(ancestors, list)
            or not ancestors
            or any(
                not isinstance(value, str)
                or _LEGACY_OWNER_IDENTITY_RE.fullmatch(value) is None
                for value in ancestors
            )
            or len(set(ancestors)) != len(ancestors)
            or identity in ancestors
            or not isinstance(legacy_ancestors, list)
            or any(
                not isinstance(value, str)
                or not value.startswith("inode:")
                or _LEGACY_OWNER_IDENTITY_RE.fullmatch(value) is None
                for value in legacy_ancestors
            )
            or len(set(legacy_ancestors)) != len(legacy_ancestors)
        ):
            raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
        key = (channel, root)
        if key in evidence:
            raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
        evidence[key] = (identity, tuple(ancestors), tuple(legacy_ancestors))
    return evidence


def _legacy_retired_owner_identity_evidence(
    payload: Mapping[str, object],
) -> list[LegacyOwner]:
    """Validate host-captured identity rows for historical ownership tombstones."""

    source_evidence = payload.get("source_evidence")
    if not isinstance(source_evidence, dict):
        raise InstanceStatePreflightError("legacy retired-owner inventory entries are invalid")
    rows = source_evidence.get("retired_owner_identities", [])
    if not isinstance(rows, list):
        raise InstanceStatePreflightError("legacy retired-owner inventory entries are invalid")
    receipt_digest = str(payload.get("receipt_digest") or "") or None
    evidence: list[LegacyOwner] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise InstanceStatePreflightError(
                "legacy retired-owner inventory entries are invalid"
            )
        channel = str(row.get("channel_id") or "").strip()
        binding_id = str(row.get("vault_binding_id") or "").strip()
        root_text = str(row.get("root") or "").strip()
        identity = str(row.get("identity") or "").strip()
        ancestors = row.get("ancestor_identities")
        legacy_ancestors = row.get("legacy_ancestor_identities")
        root = Path(root_text)
        key = (channel, binding_id)
        if (
            not channel
            or not binding_id
            or not root_text
            or not root.is_absolute()
            or str(root.expanduser().resolve(strict=False)) != root_text
            or _LEGACY_OWNER_IDENTITY_RE.fullmatch(identity) is None
            or not identity.startswith("inode:")
            or not isinstance(ancestors, list)
            or not ancestors
            or any(
                not isinstance(value, str)
                or _LEGACY_OWNER_IDENTITY_RE.fullmatch(value) is None
                for value in ancestors
            )
            or len(set(ancestors)) != len(ancestors)
            or identity in ancestors
            or not isinstance(legacy_ancestors, list)
            or any(
                not isinstance(value, str)
                or not value.startswith("inode:")
                or _LEGACY_OWNER_IDENTITY_RE.fullmatch(value) is None
                for value in legacy_ancestors
            )
            or len(set(legacy_ancestors)) != len(legacy_ancestors)
            or key in seen
        ):
            raise InstanceStatePreflightError(
                "legacy retired-owner inventory entries are invalid"
            )
        seen.add(key)
        evidence.append(
            LegacyOwner(
                channel,
                binding_id,
                root,
                identity,
                tuple(ancestors),
                tuple(legacy_ancestors),
                receipt_digest,
            )
        )
    return evidence


def _bind_legacy_owner_inventory_to_proof(
    *,
    inventory_path: Path,
    quiescence_proof: DeploymentQuiescenceProof,
    channel: str,
    host_global_root: Path,
    expected_sha256: str | None = None,
) -> DeploymentQuiescenceProof:
    """Bind the drained-owner receipt to the already-proved deployment lease."""

    _require_completed_dormant_ownership_preparation(host_global_root)
    ownership_root = Path(host_global_root).expanduser().resolve(strict=False)
    inventory = Path(inventory_path).expanduser().resolve(strict=False)
    lease_path = _deployment_lease_path(ownership_root).resolve(strict=False)
    proof_lease_path = (
        None
        if quiescence_proof.lease_path is None
        else Path(quiescence_proof.lease_path).expanduser().resolve(strict=False)
    )
    if inventory.parent != ownership_root or proof_lease_path != lease_path:
        raise InstanceStatePreflightError(
            "drained legacy-owner receipt is not bound to this host-global ownership root"
        )
    quiescence_proof.require_valid(channel_id=channel)
    controller_pid = quiescence_proof.controller_pid
    controller_start_token = quiescence_proof.controller_start_token
    if controller_pid is None or controller_start_token is None:
        raise InstanceStatePreflightError(
            "durable quiescence proof is required for drained-owner binding"
        )
    try:
        lease_metadata = lease_path.lstat()
        lease = json.loads(lease_path.read_text(encoding="utf-8"))
        controller = lease.get("controller")
        expected_controller = {
            "pid": controller_pid,
            "start_token": controller_start_token,
        }
        if (
            not stat.S_ISREG(lease_metadata.st_mode)
            or lease_metadata.st_uid != os.geteuid()
            or lease_metadata.st_mode & 0o777 != 0o600
            or lease.get("schema") != _DEPLOYMENT_LEASE_SCHEMA
            or lease.get("channel_id") != channel
            or lease.get("nonce") != quiescence_proof.nonce
            or lease.get("phase") != "proved"
            or lease.get("inventory_digest") != quiescence_proof.inventory_digest
            or lease.get("all_consumers_stopped") is not True
            or controller != expected_controller
        ):
            raise ValueError
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise InstanceStatePreflightError(
            "durable quiescence proof is required for drained-owner binding"
        ) from exc
    _require_matching_compatibility_block(
        ownership_root,
        lease,
        reconcile_from_previous_phase=True,
    )
    fence = _read_deployment_fence(ownership_root, channel)
    if (
        fence.get("deployment_nonce") != quiescence_proof.nonce
        or fence.get("controller") != controller
    ):
        raise InstanceStatePreflightError(
            "drained legacy-owner receipt does not match the active restart fence"
        )
    payload = _load_legacy_owner_inventory_payload(
        inventory,
        expected_sha256=expected_sha256,
    )
    binding_fields = {
        "deployment_nonce": quiescence_proof.nonce,
        "controller": controller,
        "quiescence_inventory_digest": quiescence_proof.inventory_digest,
    }
    if quiescence_proof.controller_namespace_digest is not None:
        binding_fields["controller_namespace_digest"] = quiescence_proof.controller_namespace_digest
    if quiescence_proof.native_execution_context is not None:
        binding_fields["native_execution_context"] = quiescence_proof.native_execution_context
    existing_binding = {
        key: payload.get(key)
        for key in (*binding_fields, "receipt_digest")
        if key in payload
    }
    if existing_binding:
        receipt_digest = str(payload.get("receipt_digest") or "")
        if (
            any(payload.get(key) != value for key, value in binding_fields.items())
            or _LEGACY_INVENTORY_SOURCE_DIGEST_RE.fullmatch(receipt_digest) is None
            or receipt_digest != _legacy_owner_receipt_digest(payload)
        ):
            raise InstanceStatePreflightError(
                "drained legacy-owner receipt is stale or forged"
            )
        bound_payload = payload
    else:
        bound_payload = payload | binding_fields
        receipt_digest = _legacy_owner_receipt_digest(bound_payload)
        bound_payload = bound_payload | {"receipt_digest": receipt_digest}

    existing_lease_digest = lease.get("owner_receipt_digest")
    if existing_lease_digest not in (None, receipt_digest):
        raise InstanceStatePreflightError(
            "proved deployment lease is bound to another drained-owner receipt"
        )
    if not existing_binding:
        from app.instance.legacy_owner_recovery import require_native_window
        require_native_window(ownership_root)
        _replace_private_json(inventory, bound_payload)
    if existing_lease_digest is None:
        from app.instance.legacy_owner_recovery import require_native_window
        require_native_window(ownership_root)
        lease = lease | {"owner_receipt_digest": receipt_digest}
        _replace_private_json(lease_path, lease)
        require_native_window(ownership_root)
        _replace_private_json(
            _legacy_deployment_lease_path(ownership_root),
            _compatibility_block_payload(lease),
        )

    bound_proof = replace(
        quiescence_proof,
        controller_pid=controller_pid,
        controller_start_token=controller_start_token,
        owner_receipt_digest=receipt_digest,
    )
    proof_path = ownership_root / "deployment-quiescence-proof.json"
    proof_payload: dict[str, object] = {
        "channel_id": bound_proof.channel_id,
        "nonce": bound_proof.nonce,
        "inventory_digest": bound_proof.inventory_digest,
        "lease_path": str(lease_path),
        "controller": expected_controller,
        "owner_receipt_digest": receipt_digest,
    }
    if bound_proof.controller_namespace_digest is not None:
        proof_payload["controller_namespace_digest"] = bound_proof.controller_namespace_digest
    if bound_proof.native_execution_context is not None:
        proof_payload["native_execution_context"] = bound_proof.native_execution_context
    from app.instance.legacy_owner_recovery import require_native_window
    require_native_window(ownership_root)
    _replace_private_json(proof_path, proof_payload)
    bound_proof.require_valid(channel_id=channel)
    return bound_proof


def _load_legacy_owner_inventory(
    inventory_path: Path,
    *,
    registry: RegistrySnapshot,
    channel: str,
    quiescence_proof: DeploymentQuiescenceProof | None = None,
    expected_sha256: str | None = None,
    require_receipt_integrity: bool = False,
    require_explicit_binding: bool = False,
    retired_owners_out: list[LegacyOwner] | None = None,
) -> list[LegacyOwner]:
    payload = _load_legacy_owner_inventory_payload(
        inventory_path,
        expected_sha256=expected_sha256,
    )
    identity_evidence = _legacy_owner_identity_evidence(payload)
    retired_owners = _legacy_retired_owner_identity_evidence(payload)
    if require_receipt_integrity:
        receipt_digest = str(payload.get("receipt_digest") or "")
        if (
            _LEGACY_INVENTORY_SOURCE_DIGEST_RE.fullmatch(receipt_digest) is None
            or receipt_digest != _legacy_owner_receipt_digest(payload)
        ):
            raise InstanceStatePreflightError(
                "drained legacy-owner receipt is stale or forged"
            )
    if quiescence_proof is not None:
        expected_controller = {
            "pid": quiescence_proof.controller_pid,
            "start_token": quiescence_proof.controller_start_token,
        }
        receipt_digest = str(payload.get("receipt_digest") or "")
        if (
            quiescence_proof.owner_receipt_digest is None
            or payload.get("deployment_nonce") != quiescence_proof.nonce
            or payload.get("controller") != expected_controller
            or payload.get("quiescence_inventory_digest")
            != quiescence_proof.inventory_digest
            or receipt_digest != quiescence_proof.owner_receipt_digest
            or receipt_digest != _legacy_owner_receipt_digest(payload)
        ):
            raise InstanceStatePreflightError(
                "drained legacy-owner receipt is not bound to this deployment proof"
            )
    if retired_owners_out is not None:
        retired_owners_out.extend(retired_owners)

    owner_payload = payload.get("owners")
    if not isinstance(owner_payload, list):
        raise InstanceStatePreflightError("legacy-owner inventory entries are invalid")
    owners: list[LegacyOwner] = []
    for item in owner_payload:
        if not isinstance(item, dict):
            raise InstanceStatePreflightError("legacy-owner inventory entry is invalid")
        owner_channel = str(item.get("channel_id") or "").strip()
        root_text = str(item.get("root") or "").strip()
        root = Path(root_text)
        if not owner_channel or not root_text or not root.is_absolute():
            raise InstanceStatePreflightError("legacy-owner inventory entry is invalid")
        try:
            (
                root_identity,
                ancestor_identities,
                legacy_ancestor_identities,
            ) = identity_evidence[(owner_channel, root_text)]
        except KeyError as exc:
            raise InstanceStatePreflightError(
                "legacy-owner inventory entries are invalid"
            ) from exc
        binding_id = str(item.get("vault_binding_id") or "").strip()
        path_matches = [
            registration
            for registration in registry.registrations.values()
            if Path(registration.path).expanduser().resolve(strict=False)
            == Path(root_text).expanduser().resolve(strict=False)
        ]
        if owner_channel == channel:
            if require_explicit_binding and (
                not binding_id
                or len(path_matches) != 1
                or binding_id != path_matches[0].vault_binding_id
            ):
                raise InstanceStatePreflightError(
                    "legacy-owner receipt binding does not match the registered root"
                )
            if not binding_id and path_matches:
                # This is a lexical correlation after the host producer has
                # authenticated the physical identity; do not inspect either
                # host root from the mount-blind deployment container.
                binding_id = path_matches[0].vault_binding_id
        owners.append(
            LegacyOwner(
                owner_channel,
                binding_id,
                root,
                root_identity,
                ancestor_identities,
                legacy_ancestor_identities,
                str(payload.get("receipt_digest"))
                if payload.get("receipt_digest") is not None
                else None,
            )
        )
    represented = {owner.vault_binding_id for owner in owners if owner.channel_id == channel}
    missing_bindings = set(registry.registrations) - represented
    if missing_bindings:
        raise InstanceStatePreflightError(
            "legacy-owner inventory omits a current-channel registration"
        )
    return owners


def _converge_authenticated_legacy_ledger(
    *,
    channel: str,
    registry: RegistrySnapshot,
    ledger: OwnershipLedger,
    owners: tuple[LegacyOwner, ...],
    retired_owners: tuple[LegacyOwner, ...] = (),
) -> LedgerSnapshot:
    """Converge a schema-v1 ledger only through its authenticated inventory seam."""

    try:
        resolved_owners = ledger.resolve_live_owner_bindings(
            owners,
            allow_legacy=True,
        )
    except LedgerError as exc:
        raise InstanceStatePreflightError(
            f"registry/ledger consistency verification failed: {exc}"
        ) from exc
    registrations = {binding_id: None for binding_id in registry.registrations}
    if registry.revision == 0:
        # A dormant registry has no registrations to compare, but it is not a
        # second authority: the complete host-validated inventory supplies the
        # exact existing bindings solely for the ledger authentication check.
        registrations.update(
            {
                owner.vault_binding_id: None
                for owner in resolved_owners
                if owner.channel_id == channel
            }
        )
    try:
        return ledger.require_registry_consistency(
            channel_id=channel,
            registrations=registrations,
            tombstones={
                binding_id: Path(item.path)
                for binding_id, item in registry.removal_tombstones.items()
            },
            transfer_lineage=tuple(
                {
                    "ownership_transfer_id": item.ownership_transfer_id,
                    "source_channel_id": item.source_channel_id,
                    "source_binding_id": item.source_binding_id,
                    "destination_channel_id": item.destination_channel_id,
                    "destination_binding_id": item.destination_binding_id,
                }
                for item in registry.transfer_lineage
            ),
            global_live_owners=resolved_owners,
            global_retired_owners=retired_owners,
            require_materialized_roots=False,
        )
    except LedgerError as exc:
        raise InstanceStatePreflightError(
            f"registry/ledger consistency verification failed: {exc}"
        ) from exc


def _materialize_authenticated_channel_registrations(
    *,
    channel: str,
    registry: VaultRegistryStore,
    ledger: OwnershipLedger,
    owners: tuple[LegacyOwner, ...],
    owners_authenticated: bool = False,
) -> RegistrySnapshot:
    """Materialize an empty registry from the already-authenticated owner receipt.

    A fresh instance-state volume can outlive the legacy app-local settings file. In
    that shape MVR-05 has enough fenced host evidence to retain an existing binding,
    but no legacy export is available to populate the channel registry. Reusing only
    binding IDs and canonical paths from the receipt keeps this recovery inside the
    existing authority seam; it never invents a new host lease or reads foreign
    configuration as an ownership source.
    """

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    channel_owners = tuple(
        owner
        for owner in owners
        if owner.channel_id == channel and owner.vault_binding_id
    )
    # Ledger evidence is read before the registry lock.  Recovery therefore
    # follows the canonical ownership-ledger -> registry-store order even when
    # retired TEST bindings need dormant tombstones materialized.
    tombstone_paths: dict[str, str] = {}
    transfer_lineage: tuple[TransferLineage, ...] = ()
    with ledger._locked(allow_legacy_rotation=True):
        key = ledger._load_or_create_key_locked(allow_create=False)
        current = ledger._load_or_create_ledger_locked(
            key, allow_create=False, allow_legacy=True
        )
        transfer_lineage = tuple(
            TransferLineage(
                source_binding_id=item.source_binding_id,
                destination_binding_id=item.destination_binding_id,
                local_instance_id=None,
                vault_id=None,
                source_channel_id=item.source_channel_id,
                destination_channel_id=item.destination_channel_id,
                # The host ledger authenticates the transfer identity and root
                # lineage, but does not retain either registry's revision. A
                # reconstructed registry records the bounded recovery epoch
                # rather than inventing source-registry metadata.
                source_registry_revision=0,
                destination_registry_revision=0,
                ownership_transfer_id=item.transfer_id,
            )
            for item in current.transfer_lineage
            if item.destination_channel_id == channel
        )
        for binding_id, lease in current.tombstones.items():
            if lease.channel_id != channel:
                continue
            root = str(
                Path(ledger._open_root(lease.sealed_root, key))
                .expanduser()
                .resolve(strict=False)
            )
            tombstone_paths[binding_id] = root
    snapshot = registry.load()
    registered_binding_ids = set(snapshot.registrations)
    owner_binding_ids = {owner.vault_binding_id for owner in channel_owners}
    expected_tombstone_ids = set(tombstone_paths)
    existing_tombstone_ids = set(snapshot.removal_tombstones)
    if not existing_tombstone_ids.issubset(expected_tombstone_ids):
        raise InstanceStatePreflightError(
            "recovered registry contains an unexpected ownership tombstone"
        )
    for binding_id, tombstone in snapshot.removal_tombstones.items():
        if str(Path(tombstone.path).expanduser().resolve(strict=False)) != tombstone_paths[binding_id]:
            raise InstanceStatePreflightError(
                "recovered registry tombstone does not match the ownership ledger"
            )
    expected_lineage_ids = {
        (
            item.ownership_transfer_id,
            item.source_channel_id,
            item.source_binding_id,
            item.destination_channel_id,
            item.destination_binding_id,
        )
        for item in transfer_lineage
    }
    existing_lineage_ids = {
        (
            item.ownership_transfer_id,
            item.source_channel_id,
            item.source_binding_id,
            item.destination_channel_id,
            item.destination_binding_id,
        )
        for item in snapshot.transfer_lineage
    }
    if not existing_lineage_ids.issubset(expected_lineage_ids):
        raise InstanceStatePreflightError(
            "recovered registry contains unexpected ownership transfer lineage"
        )
    registrations_authenticated = all(
        registration.extensions.get("provenance")
        == "authenticated_legacy_owner_inventory"
        for registration in snapshot.registrations.values()
    )
    expected_registrations = {
        owner.vault_binding_id: VaultRegistration(
            vault_binding_id=owner.vault_binding_id,
            ref=f"path:{str(owner.root.expanduser().resolve(strict=False))}",
            path=str(owner.root.expanduser().resolve(strict=False)),
            extensions={
                "status": "initialized",
                "contentEpoch": 1,
                "provenance": "authenticated_legacy_owner_inventory",
            },
        )
        for owner in channel_owners
    }
    for binding_id in registered_binding_ids & owner_binding_ids:
        existing = snapshot.registrations[binding_id]
        if existing.extensions.get("provenance") == "authenticated_legacy_owner_inventory":
            identities = (existing.vault_id, existing.local_instance_id)
            if (
                (owners_authenticated and existing != expected_registrations[binding_id])
                or not (
                    identities == (None, None)
                    or all(isinstance(value, str) and value.strip() for value in identities)
                )
                or replace(
                    existing, vault_id=None, local_instance_id=None,
                    vault_name=None, last_opened_at=None,
                ) != expected_registrations[binding_id]
            ):
                raise InstanceStatePreflightError(
                    "authenticated owner registry entry does not match its binding"
                )
            # A source-owning producer may have completed stable identities and
            # picker metadata since recovery. Preserve that exact registration
            # during finalization and any pending tombstone/lineage continuation.
            expected_registrations[binding_id] = existing
    registrations_pending = registered_binding_ids < owner_binding_ids
    tombstones_pending = existing_tombstone_ids != expected_tombstone_ids
    lineage_pending = existing_lineage_ids != expected_lineage_ids
    resumable_partial_materialization = (
        registrations_authenticated
        and registered_binding_ids.issubset(owner_binding_ids)
        and (registrations_pending or tombstones_pending or lineage_pending)
    )
    if (
        snapshot.registrations
        or snapshot.removal_tombstones
        or snapshot.transfer_lineage
    ) and not resumable_partial_materialization:
        return snapshot
    if not channel_owners:
        return snapshot
    if not owners_authenticated:
        for owner in channel_owners:
            resolved: tuple[LegacyOwner, ...] = ()
            try:
                resolved = ledger.resolve_live_owner_bindings(
                    (replace(owner, vault_binding_id=""),),
                    allow_legacy=True,
                )
            except LedgerError:
                # A committed registration may still carry a pending lease.
                # Authenticate that receipt without persisting activation; the
                # deployment-finish consistency transaction owns the write.
                try:
                    ledger.recover_or_require_active_from_host_receipt(
                        owner,
                        channel_id=channel,
                        persist=False,
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
                except LedgerError as exc:
                    raise InstanceStatePreflightError(
                        "authenticated owner does not match an active ownership lease"
                    ) from exc
                continue
            if (
                len(resolved) != 1
                or resolved[0].vault_binding_id != owner.vault_binding_id
            ):
                raise InstanceStatePreflightError(
                    "authenticated owner does not match its ownership binding"
                )
    for owner in channel_owners:
        registration = expected_registrations[owner.vault_binding_id]
        existing_registration = snapshot.registrations.get(owner.vault_binding_id)
        if existing_registration is not None:
            if existing_registration != registration:
                raise InstanceStatePreflightError(
                    "authenticated owner registry entry does not match its binding"
                )
            continue
        snapshot = registry.register(
            registration,
            expected_revision=snapshot.revision,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
    if tombstone_paths or transfer_lineage:
        transfer_lineage = tuple(
            replace(item, destination_registry_revision=snapshot.revision + 1)
            for item in transfer_lineage
        )
        tombstones = {
            binding_id: RemovalTombstone(
                vault_binding_id=binding_id,
                ref=f"path:{root}",
                path=root,
                vault_id=None,
                local_instance_id=None,
                content_epoch=1,
            )
            for binding_id, root in tombstone_paths.items()
        }
        snapshot = registry.commit_state(
            registrations=dict(snapshot.registrations),
            removal_tombstones=tombstones if tombstone_paths else None,
            transfer_lineage=transfer_lineage,
            expected_revision=snapshot.revision,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
    return snapshot


def _prepare_legacy_registry_for_mvr05_floor(
    *,
    channel: str,
    layout: InstanceStateLayout,
    registry: VaultRegistryStore,
    ledger: OwnershipLedger,
    legacy_path: Path,
    inventory_path: Path,
    quiescence_proof: DeploymentQuiescenceProof | None,
    inventory_sha256: str | None = None,
    require_populated_registry_consistency: bool = False,
) -> RegistrySnapshot:
    """Finish dormant legacy import while the MVR-05 fence is still held."""

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    snapshot = registry.load()
    if snapshot.revision != 0:
        requires_legacy_retired_evidence = (
            ledger.path.is_file()
            and ledger.key_path.is_file()
            and ledger.needs_fenced_registry_consistency()
        )
        if (
            ledger.path.is_file()
            and ledger.key_path.is_file()
            and (
                requires_legacy_retired_evidence
                or require_populated_registry_consistency
            )
        ):
            if quiescence_proof is None:
                raise InstanceStatePreflightError(
                    "durable quiescence proof is required"
                )
            populated_registry_proof = _bind_legacy_owner_inventory_to_proof(
                inventory_path=inventory_path,
                quiescence_proof=quiescence_proof,
                channel=channel,
                host_global_root=ledger.root,
                expected_sha256=inventory_sha256,
            )
            populated_registry_retired_owners: list[LegacyOwner] = []
            populated_registry_owners = _load_legacy_owner_inventory(
                inventory_path,
                registry=snapshot,
                channel=channel,
                quiescence_proof=populated_registry_proof,
                require_explicit_binding=True,
                retired_owners_out=populated_registry_retired_owners,
            )
            if requires_legacy_retired_evidence:
                expected_retired = {
                    (
                        channel,
                        binding_id,
                        str(Path(item.path).expanduser().resolve(strict=False)),
                    )
                    for binding_id, item in snapshot.removal_tombstones.items()
                }
                actual_retired = {
                    (
                        owner.channel_id,
                        owner.vault_binding_id,
                        str(owner.root.expanduser().resolve(strict=False)),
                    )
                    for owner in populated_registry_retired_owners
                    if owner.channel_id == channel
                }
                if actual_retired != expected_retired:
                    raise InstanceStatePreflightError(
                        "legacy-owner inventory tombstones do not match the registered channel"
                    )
            _converge_authenticated_legacy_ledger(
                channel=channel,
                registry=snapshot,
                ledger=ledger,
                owners=tuple(populated_registry_owners),
                retired_owners=tuple(populated_registry_retired_owners),
            )
        return snapshot

    bound_proof = quiescence_proof
    owners: list[LegacyOwner] | None = None
    legacy_settings: AppLocalSettings | None = None
    if legacy_path.is_file():
        if quiescence_proof is None:
            raise InstanceStatePreflightError("durable quiescence proof is required")
        bound_proof = _bind_legacy_owner_inventory_to_proof(
            inventory_path=inventory_path,
            quiescence_proof=quiescence_proof,
            channel=channel,
            host_global_root=ledger.root,
            expected_sha256=inventory_sha256,
        )
        owners = _load_legacy_owner_inventory(
            inventory_path,
            registry=snapshot,
            channel=channel,
            quiescence_proof=bound_proof,
        )
        legacy_settings = AppLocalSettingsStore(legacy_path).load()
        # A fresh host must reject invalid owner identity before ledger.load()
        # can create the protected key and ledger artifacts. Established
        # ledgers may still resolve omitted legacy identities below.
        if not ledger.path.is_file() or not ledger.key_path.is_file():
            if any(
                owner.channel_id != channel and not owner.vault_binding_id.strip()
                for owner in owners
            ):
                raise InstanceStatePreflightError(
                    "legacy-owner inventory contains an unbound foreign owner"
                )
        known_paths = {
            Path(known.path).expanduser().resolve(strict=False)
            for known in legacy_settings.known_vaults.values()
        }
        current_owner_paths = {
            owner.root.expanduser().resolve(strict=False)
            for owner in owners
            if owner.channel_id == channel
        }
        if current_owner_paths != known_paths:
            raise InstanceStatePreflightError(
                "legacy registry and current-channel owner inventory do not correlate"
            )

    try:
        established = ledger.load()
    except LedgerError:
        if not ledger.path.is_file() or not ledger.key_path.is_file():
            raise
        if bound_proof is None:
            raise InstanceStatePreflightError("durable quiescence proof is required")
        if owners is None:
            # An established v1 ledger can outlive the legacy app-local file.
            # Bind the host-produced owner receipt before loading it with the
            # proof, so the no-legacy-file recovery path has the same
            # authenticated handoff as a dormant legacy import.
            bound_proof = _bind_legacy_owner_inventory_to_proof(
                inventory_path=inventory_path,
                quiescence_proof=bound_proof,
                channel=channel,
                host_global_root=ledger.root,
                expected_sha256=inventory_sha256,
            )
            owners = _load_legacy_owner_inventory(
                inventory_path,
                registry=snapshot,
                channel=channel,
                quiescence_proof=bound_proof,
            )
        _converge_authenticated_legacy_ledger(
            channel=channel,
            registry=snapshot,
            ledger=ledger,
            owners=tuple(owners),
        )
        owners = list(
            ledger.resolve_live_owner_bindings(owners, allow_legacy=True)
        )
        established = ledger.require_existing()

    if not legacy_path.is_file():
        return snapshot

    if bound_proof is None or owners is None or legacy_settings is None:
        raise InstanceStatePreflightError("legacy import preflight is incomplete")
    if established.legacy_bootstrap_complete:
        owners = list(
            ledger.resolve_live_owner_bindings(owners, allow_legacy=True)
        )
    if any(
        owner.channel_id != channel and not owner.vault_binding_id.strip()
        for owner in owners
    ):
        raise InstanceStatePreflightError(
            "legacy-owner inventory contains an unbound foreign owner"
        )
    known_paths = {
        Path(known.path).expanduser().resolve(strict=False)
        for known in legacy_settings.known_vaults.values()
    }
    current_owner_paths = {
        owner.root.expanduser().resolve(strict=False)
        for owner in owners
        if owner.channel_id == channel
    }
    if current_owner_paths != known_paths:
        raise InstanceStatePreflightError(
            "legacy registry and current-channel owner inventory do not correlate"
        )
    binding_by_ref: dict[str, str] = {}
    for ref, known in legacy_settings.known_vaults.items():
        matches = [
            owner.vault_binding_id
            for owner in owners
            if owner.vault_binding_id
            and owner.root.expanduser().resolve(strict=False)
            == Path(known.path).expanduser().resolve(strict=False)
        ]
        if len(set(matches)) > 1:
            raise InstanceStatePreflightError(
                "legacy import binding correlation is ambiguous"
            )
        if matches:
            binding_by_ref[ref] = matches[0]
    exporter = LegacyRegistryFinalExport(layout)
    final = exporter.export_final_after_stop(
        legacy_path,
        quiescence_proof=bound_proof,
        host_global_root=ledger.root,
        owner_receipt_path=inventory_path,
    )
    exporter.import_final_export(
        final,
        quiescence_proof=bound_proof,
        host_global_root=ledger.root,
        owner_receipt_path=inventory_path,
        binding_by_ref=binding_by_ref or None,
    )
    snapshot = registry.load()
    owners = _load_legacy_owner_inventory(
        inventory_path,
        registry=snapshot,
        channel=channel,
        quiescence_proof=bound_proof,
    )
    established = ledger.require_existing()
    if any(not owner.vault_binding_id.strip() for owner in owners):
        raise InstanceStatePreflightError(
            "legacy-owner inventory contains an owner without an authenticated binding identity"
        )
    if not established.legacy_bootstrap_complete:
        ledger.bootstrap_legacy_owners(
            owners,
            inventory_complete=True,
            writers_drained=True,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
    else:
        _converge_authenticated_legacy_ledger(
            channel=channel,
            registry=snapshot,
            ledger=ledger,
            owners=tuple(owners),
        )
    return snapshot


def _finish_instance_state_deployment(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    legacy_path: Path,
    inventory_path: Path,
    backup_root: Path,
    restore_root: Path | None,
    quiescence_proof: DeploymentQuiescenceProof | None,
) -> dict[str, object]:
    """Serialize finalization against authority and other producer transitions."""

    state_mount = _assert_mount_root(instance_state_root, "instance-state")
    ownership_root = _assert_mount_root(host_global_root, "host-global")
    layout = InstanceStateLayout.for_channel(state_mount, channel)
    layout.require_existing()
    with _deployment_admission_locked(ownership_root):
        with _producer_transition_locked(layout):
            return _finish_instance_state_deployment_locked(
                channel=channel,
                instance_state_root=state_mount,
                host_global_root=ownership_root,
                legacy_path=legacy_path,
                inventory_path=inventory_path,
                backup_root=backup_root,
                restore_root=restore_root,
                quiescence_proof=quiescence_proof,
            )


def _release_instance_state_deployment_lease(
    *,
    channel: str,
    host_global_root: Path,
    controller_pid: int,
    controller_start_token: str,
) -> dict[str, object]:
    """Surrender an abandoned deployment's own host-global lease.

    Called by the producer's own failure path between ``deployment-begin``
    and ``deployment-finish``. This is a self-release: it only ever clears a
    lease whose recorded channel and controller match the caller's own
    identity, so it can never disturb a lease still owned by a live or
    unrelated deployment, and it is a no-op once ``deployment-finish`` has
    already cleared the lease it was guarding.
    """

    ownership_root = _assert_mount_root(host_global_root, "host-global")
    controller = {"pid": controller_pid, "start_token": controller_start_token}
    from app.instance.legacy_owner_recovery import native_operation_refusal
    with native_operation_refusal(ownership_root) as observe_native, _deployment_admission_locked(ownership_root):
        observe_native()
        _require_completed_dormant_ownership_preparation(ownership_root)
        lease_path = _deployment_lease_path(ownership_root)
        if not lease_path.exists():
            root_lease_path = _legacy_deployment_lease_path(ownership_root)
            if not root_lease_path.exists():
                return {"released": False, "reason": "no-active-lease"}
            try:
                root_lease = _read_legacy_deployment_lease(ownership_root)
            except InstanceStatePreflightError:
                return {"released": False, "reason": "lease-unreadable"}
            if root_lease.get("channel_id") != channel:
                return {"released": False, "reason": "channel-mismatch"}
            if root_lease.get("controller") != controller:
                return {"released": False, "reason": "controller-mismatch"}
            existing_result = root_lease.get("result")
            if (
                root_lease.get("schema")
                != _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
                or root_lease.get("phase") != "cleanup"
                or not isinstance(existing_result, dict)
                or existing_result.get("channel") != channel
            ):
                return {"released": False, "reason": "no-active-lease"}
            receipt = _complete_instance_state_deployment_cleanup(ownership_root)
            return receipt | {"released": True, "reason": "already-in-cleanup"}
        try:
            lease = _read_deployment_lease(ownership_root)
        except InstanceStatePreflightError:
            return {"released": False, "reason": "lease-unreadable"}
        if lease.get("channel_id") != channel:
            return {"released": False, "reason": "channel-mismatch"}
        if lease.get("controller") != controller:
            return {"released": False, "reason": "controller-mismatch"}
        if lease.get("phase") == "cleanup":
            existing_result = lease.get("result")
            if not (
                isinstance(existing_result, dict)
                and existing_result.get("channel") == channel
            ):
                return {"released": False, "reason": "cleanup-receipt-invalid"}
            receipt = _complete_instance_state_deployment_cleanup(ownership_root)
            return receipt | {"released": True, "reason": "already-in-cleanup"}
        root_lease_path = _legacy_deployment_lease_path(ownership_root)
        result: dict[str, object] = {
            "channel": channel,
            "restart_fence_cleared": True,
            "aborted": True,
        }
        cleanup_lease = lease | {"phase": "cleanup", "result": result}
        _replace_private_json(lease_path, cleanup_lease)
        _replace_private_json(
            root_lease_path, _compatibility_block_payload(cleanup_lease)
        )
        receipt = _complete_instance_state_deployment_cleanup(ownership_root)
        return receipt | {"released": True, "reason": "abandoned-deployment"}


def _recover_lost_ownership_lease(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    backup_root: Path,
    quiescence_proof_path: Path,
    owner_receipt_path: Path,
    vault_binding_id: str,
) -> dict[str, object]:
    """Recover one uniquely proven missing lease inside the stopped fence."""

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    state_mount = _assert_mount_root(instance_state_root, "instance-state")
    ownership_root = _assert_mount_root(host_global_root, "host-global")
    layout = InstanceStateLayout.for_channel(state_mount, channel)
    layout.require_existing()
    proof = _load_deployment_quiescence_proof(quiescence_proof_path)
    proof.require_canonical_authority(
        channel_id=channel,
        host_global_root=ownership_root,
        owner_receipt_path=owner_receipt_path,
    )
    registry = VaultRegistryStore(layout.registry_path).load()
    registration = registry.registrations.get(vault_binding_id)
    if registration is None or len(registry.registrations) != 1:
        raise InstanceStatePreflightError(
            "lost ownership recovery requires exactly one registered owner"
        )
    backup = InstanceStateBackup(layout, OwnershipLedger(ownership_root))
    with _deployment_admission_locked(ownership_root):
        with _producer_transition_locked(layout):
            receipt = backup.create_lost_lease_recovery_backup(
                backup_root,
                quiescence_proof=proof,
                owner_receipt_path=owner_receipt_path,
                vault_binding_id=vault_binding_id,
            )
            lease = backup.ledger.recover_missing_active(
                channel_id=channel,
                vault_binding_id=vault_binding_id,
                root=Path(registration.path),
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
    return {
        "channel": channel,
        "recovered": True,
        "backup_verified": receipt.manifest_path.is_file(),
        "lease_state": lease.state,
        "recovery_receipt": "lost-lease-recovery-v1",
    }


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _complete_instance_state_deployment_cleanup(
    host_global_root: Path,
) -> dict[str, object]:
    """Complete the durable cleanup phase and return its stored receipt."""

    _require_completed_dormant_ownership_preparation(host_global_root)
    ownership_root = Path(host_global_root).expanduser().resolve(strict=False)
    public_path = _deployment_lease_path(ownership_root)
    root_path = _legacy_deployment_lease_path(ownership_root)
    root_authority = _read_legacy_deployment_lease(ownership_root)
    if root_authority.get("schema") != _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA:
        raise InstanceStatePreflightError(
            "valid deployment cleanup compatibility block is required"
        )
    if public_path.exists():
        lease = _read_deployment_lease(ownership_root)
        _require_matching_compatibility_block(
            ownership_root,
            lease,
            reconcile_from_previous_phase=True,
        )
        result = lease.get("result")
        channel = lease.get("channel_id")
    else:
        lease = root_authority
        result = root_authority.get("result")
        channel = root_authority.get("channel_id")
    if (
        lease.get("phase") != "cleanup"
        or not isinstance(channel, str)
        or not isinstance(result, dict)
        or result.get("channel") != channel
        or result.get("restart_fence_cleared") is not True
    ):
        raise InstanceStatePreflightError(
            "valid deployment cleanup receipt is required"
    )
    _deployment_fence_path(ownership_root, channel).unlink(missing_ok=True)
    (ownership_root / "deployment-quiescence-proof.json").unlink(missing_ok=True)
    _fsync_directory(ownership_root)
    public_path.unlink(missing_ok=True)
    _fsync_directory(_deployment_public_root(ownership_root))
    current_root = _read_legacy_deployment_lease(ownership_root)
    if (
        current_root.get("schema")
        != _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
        or current_root.get("phase") != "cleanup"
        or current_root.get("result") != result
        or current_root.get("channel_id") != channel
    ):
        raise InstanceStatePreflightError(
            "deployment cleanup compatibility block changed"
        )
    root_path.unlink()
    _fsync_directory(ownership_root)
    return dict(result)


def _finish_instance_state_deployment_locked(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    legacy_path: Path,
    inventory_path: Path,
    backup_root: Path,
    restore_root: Path | None,
    quiescence_proof: DeploymentQuiescenceProof | None,
) -> dict[str, object]:
    """Finalize legacy state while stopped, then clear the restart fence."""

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    _require_completed_dormant_ownership_preparation(host_global_root)
    state_mount = _assert_mount_root(instance_state_root, "instance-state")
    ownership_root = _assert_mount_root(host_global_root, "host-global")
    if _deployment_lease_path(ownership_root).exists():
        active_lease = _read_deployment_lease(ownership_root)
        _require_matching_compatibility_block(
            ownership_root,
            active_lease,
            reconcile_from_previous_phase=True,
        )
        if active_lease.get("phase") == "cleanup":
            if active_lease.get("channel_id") != channel:
                raise InstanceStatePreflightError(
                    "deployment cleanup targets another channel"
                )
            return _complete_instance_state_deployment_cleanup(ownership_root)
    else:
        root_authority = _read_legacy_deployment_lease(ownership_root)
        if (
            root_authority.get("schema")
            == _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA
            and root_authority.get("phase") == "cleanup"
            and root_authority.get("channel_id") == channel
        ):
            return _complete_instance_state_deployment_cleanup(ownership_root)
        raise InstanceStatePreflightError(
            "public deployment lease is required"
        )
    if quiescence_proof is None:
        raise InstanceStatePreflightError("durable quiescence proof is required")
    quiescence_proof.require_valid(channel_id=channel)
    _read_deployment_fence(ownership_root, channel)
    quiescence_proof = _bind_legacy_owner_inventory_to_proof(
        inventory_path=inventory_path,
        quiescence_proof=quiescence_proof,
        channel=channel,
        host_global_root=ownership_root,
    )
    layout = InstanceStateLayout.for_channel(state_mount, channel)
    layout.ensure()
    ledger = OwnershipLedger(ownership_root)
    backup = InstanceStateBackup(layout, ledger)
    store = VaultRegistryStore(layout.registry_path)
    source = Path(legacy_path).expanduser().resolve(strict=False)
    if source.is_file() and store.load().revision == 0:
        # The finalizer is independently callable after a stopped-window
        # failure. Route its dormant import through the same complete
        # preflight as MVR-05 floor admission so a rejected foreign owner
        # cannot leave a revision-one registry behind for the next retry.
        _prepare_legacy_registry_for_mvr05_floor(
            channel=channel,
            layout=layout,
            registry=store,
            ledger=ledger,
            legacy_path=source,
            inventory_path=inventory_path,
            quiescence_proof=quiescence_proof,
        )
    receipt_value = active_lease.get("scalar_roll_forward")
    scalar_roll_forward_merged = False
    if "scalar_roll_forward" in active_lease:
        if (
            not isinstance(receipt_value, dict)
            or receipt_value.get("status") != "merged"
            or receipt_value.get("deployment_nonce") != quiescence_proof.nonce
            or receipt_value.get("channel_id") != channel
            or not _scalar_roll_forward_receipt_matches_registry(
                receipt_value,
                store.load(),
            )
        ):
            raise InstanceStatePreflightError(
                "committed scalar roll-forward deployment receipt is invalid"
            )
        if restore_root is not None:
            raise InstanceStatePreflightError(
                "scalar roll-forward finalization cannot restore instance state"
            )
        scalar_roll_forward_merged = True

    if restore_root is not None:
        backup.restore(
            restore_root,
            quiescence_proof=quiescence_proof,
            owner_receipt_path=inventory_path,
        )

    has_registry_state = layout.registry_path.is_file() or (
        store.snapshot_path.is_file() and store.snapshot_checksum_path.is_file()
    )
    had_populated_registry = has_registry_state and store.load().revision > 0
    final_fingerprint: str | None = None
    if source.is_file():
        exporter = LegacyRegistryFinalExport(layout)
        final = exporter.export_final_after_stop(
            source,
            quiescence_proof=quiescence_proof,
            host_global_root=ownership_root,
            owner_receipt_path=inventory_path,
        )
        final_fingerprint = final.fingerprint
        if not layout.registry_path.is_file() or store.load().revision == 0:
            exporter.import_final_export(
                final,
                quiescence_proof=quiescence_proof,
                host_global_root=ownership_root,
                owner_receipt_path=inventory_path,
            )
        else:
            exporter.preserve_final_export(
                final,
                quiescence_proof=quiescence_proof,
                host_global_root=ownership_root,
                owner_receipt_path=inventory_path,
            )
    elif not layout.registry_path.is_file():
        store.load()

    registry = store.load()
    if (
        had_populated_registry
        and restore_root is None
        and (not ledger.path.is_file() or not ledger.key_path.is_file())
    ):
        # Do not let a populated registry recreate missing host-global
        # authority. Established v1 ledgers still proceed below because both
        # protected artifacts exist and are routed through fenced migration.
        ledger.require_existing()
    legacy_registry_migration = False
    try:
        established = ledger.require_existing()
    except LedgerError:
        established = None
        if ledger.path.is_file() and ledger.key_path.is_file():
            try:
                legacy_registry_migration = (
                    ledger.needs_fenced_registry_consistency()
                )
            except LedgerError:
                # Existing protected artifacts remain authoritative even
                # when their migration preflight is malformed; let the
                # established materializer path fail closed.
                legacy_registry_migration = True
    owners = _load_legacy_owner_inventory(
        inventory_path,
        registry=registry,
        channel=channel,
        quiescence_proof=quiescence_proof,
    )
    pending_legacy_owners: list[LegacyOwner] = []
    bootstrap_incomplete = (
        (established is None and not legacy_registry_migration)
        or (
            established is not None
            and not established.legacy_bootstrap_complete
            and established.schema != LEGACY_LEDGER_SCHEMA
        )
    )
    explicitly_bound_owners = tuple(
        owner for owner in owners if owner.vault_binding_id
    )
    if established is not None and established.legacy_bootstrap_complete:
        recovery_failed = False
        try:
            # Receipt-proven pending owners need the recovery transition even
            # when an interrupted materialization has not written their
            # registration yet. Active and missing leases still reach the
            # canonical consistency path below so its diagnostics stay stable.
            for pending_owner in owners:
                registration_lease = established.leases.get(
                    pending_owner.vault_binding_id
                )
                if (
                    pending_owner.channel_id == channel
                    and pending_owner.vault_binding_id
                    and registration_lease is not None
                    and registration_lease.state == "pending"
                ):
                    ledger.recover_or_require_active_from_host_receipt(
                        pending_owner,
                        channel_id=channel,
                        persist=False,
                        _capability=_STORAGE_MUTATION_CAPABILITY,
                    )
                    pending_legacy_owners.append(pending_owner)
            # Foreign receipt owners are complete host-validated evidence,
            # not this channel's mount-blind config candidates. Require each
            # omitted foreign binding to resolve before the compatibility path
            # below may skip a current-channel unadopted candidate.
            foreign_owners_without_bindings = tuple(
                owner
                for owner in owners
                if owner.channel_id != channel and not owner.vault_binding_id
            )
            ledger.resolve_live_owner_bindings(foreign_owners_without_bindings)
            owners = list(
                ledger.resolve_live_owner_bindings(owners, skip_unadopted=True)
            )
        except (FilesystemIdentityError, LedgerError):
            recovery_failed = True
        if recovery_failed:
            # Raise after leaving the handler so Python cannot retain a
            # mount-only recovery exception in __context__.
            raise InstanceStatePreflightError(
                "host-validated legacy-owner binding or lease recovery is invalid"
            )
    else:
        if any(
            owner.channel_id != channel and not owner.vault_binding_id.strip()
            for owner in owners
        ):
            raise InstanceStatePreflightError(
                "legacy-owner inventory contains an unbound foreign owner"
            )
        owners = [
            owner
            if owner.vault_binding_id
            else replace(
                owner,
                vault_binding_id=(
                    "legacy-"
                    f"{owner.channel_id}-"
                    f"{hashlib.sha256((owner.channel_id + chr(0) + str(owner.root)).encode()).hexdigest()[:20]}"
                ),
            )
            for owner in owners
        ]
    if len({owner.vault_binding_id for owner in owners}) != len(owners):
        raise InstanceStatePreflightError("legacy-owner inventory repeats a binding identity")
    if bootstrap_incomplete and explicitly_bound_owners:
        for owner in explicitly_bound_owners:
            try:
                resolved = ledger.resolve_live_owner_bindings(
                    (replace(owner, vault_binding_id=""),),
                    allow_legacy=True,
                )
            except LedgerError as exc:
                raise InstanceStatePreflightError(
                    "authenticated owner does not match its ownership binding"
                ) from exc
            if (
                len(resolved) != 1
                or resolved[0].vault_binding_id != owner.vault_binding_id
            ):
                raise InstanceStatePreflightError(
                    "authenticated owner does not match its ownership binding"
                )
    if bootstrap_incomplete:
        try:
            # A fresh or incomplete ledger is the authority that materialization
            # will authenticate against. Establish it first so the registry
            # path never has to infer ownership from an unbound receipt.
            established = ledger.bootstrap_legacy_owners(
                owners,
                inventory_complete=True,
                writers_drained=True,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
        except (LedgerError, InstanceStatePreflightError) as exc:
            raise InstanceStatePreflightError(
                "host-validated legacy-owner bootstrap failed"
            ) from exc
    registry = _materialize_authenticated_channel_registrations(
        channel=channel,
        registry=store,
        ledger=ledger,
        owners=tuple(owners),
    )
    try:
        ledger_snapshot = backup._require_registry_ledger_consistency(
            registry=registry,
            ledger=ledger,
            global_live_owners=tuple(owners),
            require_materialized_owner_roots=False,
            pending_legacy_owners=tuple(pending_legacy_owners),
        )
    except InstanceStatePreflightError as exc:
        if established is not None and established.legacy_bootstrap_complete:
            raise InstanceStatePreflightError(
                f"backup registry/ledger consistency verification failed: {exc}"
            ) from exc
        try:
            ledger_snapshot = ledger.bootstrap_legacy_owners(
                owners,
                inventory_complete=True,
                writers_drained=True,
                _capability=_STORAGE_MUTATION_CAPABILITY,
            )
        except (LedgerError, InstanceStatePreflightError) as exc:
            raise InstanceStatePreflightError(
                "host-validated legacy-owner bootstrap failed"
            ) from exc
    if not ledger_snapshot.legacy_bootstrap_complete:
        ledger_snapshot = ledger.bootstrap_legacy_owners(
            owners,
            inventory_complete=True,
            writers_drained=True,
            _capability=_STORAGE_MUTATION_CAPABILITY,
        )
    if scalar_roll_forward_merged:
        ledger.require_scalar_rollback_ready(
            channel_id=channel,
            registrations={
                binding_id: None for binding_id in registry.registrations
            },
        )
    # The preceding consistency check compares the receipt's host-validated
    # inode/ancestor evidence to the ledger's authenticated fingerprints.  Do
    # not re-materialize registry paths in this mount-blind deployment step.
    if not ledger_snapshot.legacy_bootstrap_complete:
        raise InstanceStatePreflightError("legacy owner bootstrap did not complete")

    backup_receipt = backup.create(
        backup_root,
        quiescence_proof=quiescence_proof,
        owner_receipt_path=inventory_path,
        # Host-side quiescence has already proven materialized roots. The
        # backup verifier stages bytes in a mount-blind scratch namespace, so
        # retain exact receipt-to-registry binding without recomputing inode
        # identity there.
        require_materialized_owner_roots=False,
    )
    result: dict[str, object] = {
        "channel": channel,
        "registry_revision": registry.revision,
        "final_fingerprint": final_fingerprint,
        "backup_manifest": str(backup_receipt.manifest_path),
        "restart_fence_cleared": True,
        "scalar_roll_forward_merged": scalar_roll_forward_merged,
    }
    lease_path = _deployment_lease_path(ownership_root)
    lease = _read_deployment_lease(ownership_root)
    _require_matching_compatibility_block(ownership_root, lease)
    if (
        lease.get("channel_id") != channel
        or lease.get("phase") != "proved"
        or lease.get("nonce") != quiescence_proof.nonce
    ):
        raise InstanceStatePreflightError(
            "proved deployment lease changed before cleanup"
        )
    cleanup_lease = lease | {"phase": "cleanup", "result": result}
    _replace_private_json(lease_path, cleanup_lease)
    _replace_private_json(
        _legacy_deployment_lease_path(ownership_root),
        _compatibility_block_payload(cleanup_lease),
    )
    return _complete_instance_state_deployment_cleanup(ownership_root)


def require_existing_authority_cutover_ready(
    *,
    channel_id: str,
    registry_path: Path,
    host_global_root: Path,
    vault_binding_id: str,
    vault_root: Path,
) -> None:
    """Qualify an explicit nonprod binding without initialization or recovery.

    The caller proves the existing writer mounts and supplies their qualified
    registry view. This facade reads existing identities and physical ownership
    with read-only locks; only the stopped-window producer may activate authority.
    """
    if channel_id not in {"dev", "test"}:
        raise RegistryError("nonprod authority qualification required")
    for path in (vault_root, host_global_root, registry_path):
        if not path.exists() or any(p.is_symlink() for p in (path, *path.parents)):
            raise RegistryError("existing authority input unavailable")
    snapshot = VaultRegistryStore(registry_path).read_existing()
    target = snapshot.registrations.get(vault_binding_id)
    if target is None or not target.vault_id or not target.local_instance_id:
        raise RegistryError("initialized authority binding required")
    if target.path not in {str(vault_root), "/app/vault"}:
        raise RegistryError("authority binding root mismatch")
    settings = vault_root / "settings"
    for name in ("vault.md", "local.md", "paths.md", "workflow.md", "design-handoff.md", "companion-ui.md"):
        path = settings / name
        if not path.is_file() or path.is_symlink() or settings.is_symlink():
            raise RegistryError("initialized authority settings required")
    identities = []
    for name, field in (("vault.md", "vaultId"), ("local.md", "localInstanceId")):
        text = (settings / name).read_text(encoding="utf-8")
        if not text.startswith("---\n") or len(text.split("---", 2)) != 3:
            raise RegistryError("initialized authority identity required")
        payload = yaml.safe_load(text.split("---", 2)[1])
        if not isinstance(payload, dict):
            raise RegistryError("initialized authority identity required")
        identities.append(payload.get(field))
    if identities != [target.vault_id, target.local_instance_id]:
        raise RegistryError("authority identity mismatch")
    OwnershipLedger(host_global_root).require_scalar_rollback_ready(
        channel_id=channel_id,
        registrations={key: vault_root if key == vault_binding_id else None for key in snapshot.registrations},
        recover_rotation=False,
    )


def open_default_vault_service(registry_path: Path) -> InstanceDefaultVaultService:
    """Hand the sealed storage-mutation capability to the MVR-02 default service.

    This module is one of the sanctioned importers of the private capability
    (`importlinter.ini :: instance-storage-capability-protected`), so the API
    router and the headless CLI can both obtain a mutating service without
    reaching the seal themselves.
    """

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    return InstanceDefaultVaultService(
        VaultRegistryStore(Path(registry_path)),
        capability=_STORAGE_MUTATION_CAPABILITY,
    )


def open_vault_dimension_service(registry_path: Path) -> "VaultDimensionService":
    """Hand the sealed storage-mutation capability to the MVR-04 dimension service.

    Same sanctioned-importer pattern as :func:`open_default_vault_service`: the API router
    and the headless CLI both obtain a mutating service without reaching the seal.
    """

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY
    from app.instance.vault_dimensions import (
        VaultDimensionService,
        emit_dimension_mutation_event,
    )

    return VaultDimensionService(
        VaultRegistryStore(Path(registry_path)),
        capability=_STORAGE_MUTATION_CAPABILITY,
        emit_event=emit_dimension_mutation_event,
    )


def local_operator_principal_path(registry_path: Path) -> Path:
    """The private delegated-role record, a sibling of the registry.

    It lives under the same MVR-01 instance-state boundary (mode-0700 directory,
    mode-0600 file). Native installs resolve the same layout inside private
    app-data.
    """

    return Path(registry_path).parent / PRINCIPAL_RECORD_FILENAME


def open_local_operator_principal_store(registry_path: Path) -> LocalOperatorPrincipalStore:
    """Open the MVR-03 delegated-role store next to the instance registry.

    Mutating methods still require the sealed capability; production callers pass
    it through `local_operator_storage_capability()` below, matching the MVR-02
    factory pattern.
    """

    return LocalOperatorPrincipalStore(local_operator_principal_path(registry_path))


def declare_operations_acceptance_fixture(*, registry_path: Path, binding_id: str,
                                         operation_id: str) -> int:
    """Record finite fixture metadata inside an existing admitted operator window.

    This declaration issues no identity, consent, binding or write authority.
    The explicit native preparer owns its intent and partial-effect receipts.
    """
    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY
    from app.instance.scalar_binding_runtime import current_binding_effect_runtime, validate_frozen_binding_runtime
    from uuid import UUID
    profile = "native-operations-acceptance.v1"

    if str(UUID(operation_id)) != operation_id:
        raise RegistryError("invalid original fixture operation")
    runtime = current_binding_effect_runtime()
    if (runtime is None or runtime.vault_binding_id != binding_id
        or runtime.registry_store.path != registry_path):
        raise RegistryError("fixture declaration requires its admitted binding window")
    validate_frozen_binding_runtime(runtime)
    registry = runtime.registry_store
    snapshot = registry.load()
    registration = snapshot.registrations[binding_id]
    if (registration.extensions.get("status") != "initialized"
        or any(profile in row.extensions for row in snapshot.registrations.values())):
        raise RegistryError("fixture declaration already exists or binding is uninitialized")
    updated = registry.update_registration(replace(registration,
        extensions={**registration.extensions, profile: {"operation_id": operation_id}}),
        expected_revision=snapshot.revision, _capability=_STORAGE_MUTATION_CAPABILITY)
    return updated.revision


def local_operator_storage_capability() -> object:
    """Hand the sealed storage-mutation capability to MVR-03's durable writers."""

    from app.instance._storage_boundary import _STORAGE_MUTATION_CAPABILITY

    return _STORAGE_MUTATION_CAPABILITY


def _default_vault_command(args: argparse.Namespace) -> int:
    """Headless MVR-02 get/set/clear through the same service the API uses.

    Prints only the redacted receipt: binding identity, provenance, and registry
    revision. No content-root path or other raw binding payload leaves the
    instance through this surface.
    """

    service = open_default_vault_service(Path(args.registry_path))
    try:
        if args.command == "default-vault-get":
            receipt = service.get()
        elif args.command == "default-vault-set":
            receipt = service.set(args.vault_binding_id)
        else:
            receipt = service.clear()
    except (VaultSelectionError, RegistryDefaultConflict) as exc:
        print(
            json.dumps(
                {"ok": False, "consumer": args.consumer, "error": str(exc)},
                sort_keys=True,
            )
        )
        return 1
    # Deliberately no registry/content path in the receipt: `read-revision` owns
    # path-identity proof, and this surface stays redaction-safe to paste.
    payload: dict[str, object] = {
        "ok": True,
        "consumer": args.consumer,
        **receipt.as_dict(),
    }
    print(json.dumps(payload, sort_keys=True))
    return 0


def _background_consumers() -> frozenset[str]:
    from app.instance.background_authority import BACKGROUND_CONSUMERS

    return BACKGROUND_CONSUMERS


def open_background_role_store(registry_path: Path) -> "BackgroundRuntimeRoleStore":
    """Open the MVR-06A delegated background-role store beside the registry."""

    from app.instance.background_authority import (
        BackgroundRuntimeRoleStore,
        background_role_path,
    )

    return BackgroundRuntimeRoleStore(background_role_path(Path(registry_path)))


def open_background_intent_admin_service(
    registry_path: Path,
) -> "BackgroundIntentAdminService":
    """The one staged background-intent service behind the API router and the CLI."""

    from app.instance.background_authority import BackgroundIntentAdminService

    return BackgroundIntentAdminService(VaultRegistryStore(Path(registry_path)))


def _start_background_supervisor(runtime: InstanceRegistryRuntime, consumer: str) -> None:
    """MVR-06B: after the bridge handoff, start the supervisor from durable intent.

    Durable intent is the only binding authority; a phase journal that disagrees is reported
    loudly. A failed lifecycle is reported the same way; it never redirects to another binding.
    """

    import logging

    from app.instance.background_supervisor import (
        BackgroundLifecycleSupervisor,
        durable_background_state,
    )
    from app.instance.settings_rebind import SettingsRebindRecord

    from app.instance.vault_registry import many_binding_dispatch_enabled

    snapshot = runtime.registry.load()
    state = durable_background_state(snapshot)
    if state is None:
        return
    # MVR-06D: a many-binding explicit set has no single journal candidate; the journal is
    # a compatibility-mode projection only.
    if snapshot.settings_rebind is not None and not many_binding_dispatch_enabled(snapshot):
        record = SettingsRebindRecord.from_payload(snapshot.settings_rebind)
        running = tuple(
            item
            for item in state.binding_ids
            if item in snapshot.registrations
            and snapshot.registrations[item].extensions.get("lifecycleState") is None
        )
        journal = () if record.candidate_binding_id is None else (record.candidate_binding_id,)
        candidate = snapshot.registrations.get(record.candidate_binding_id or "")
        # A sealed candidate is a removal/reactivation awaiting recovery, whose watcher must
        # be able to start and acknowledge; it reconciles from its own journal.
        sealed = candidate is not None and candidate.extensions.get("lifecycleState") is not None
        if record.phase != "prepared" and not sealed and journal != running:
            # Durable intent is the authority and each mismatch has its own convergence
            # (retry or lifecycle recovery), some of which need these very consumers up.
            logging.getLogger(__name__).error(
                "the settings rebind phase journal disagrees with durable background intent; "
                "retry the interrupted command or run python -m app.cli binding-lifecycle-recover"
            )
    lifecycles = BackgroundLifecycleSupervisor.for_runtime(
        registry_path=runtime.layout.registry_path,
        ownership_root=runtime.ledger.root,
        channel_id=runtime.layout.channel_id,
        consumer=consumer,
    ).start_all()
    log = logging.getLogger(__name__)
    for lifecycle in lifecycles:
        if lifecycle.status == "failed":
            log.error("background lifecycle failed at startup: %s", lifecycle.health())
        else:
            log.info("background lifecycle started: %s", lifecycle.health())


def _require_background_authority(registry_path: Path) -> object:
    from app.instance.background_authority import require_background_runtime_authority

    return require_background_runtime_authority(
        VaultRegistryStore(Path(registry_path)),
        principal_store=open_local_operator_principal_store(Path(registry_path)),
        role_store=open_background_role_store(Path(registry_path)),
    )


_BINDING_RELOCATION_COMMANDS = frozenset({"binding-relocate"})

BACKGROUND_COMMANDS = (
    "background-authority-cutover",
    "background-supervisor-handoff",
    "binding-relocate",
    "background-authority-show",
    "background-role-revoke",
    "background-role-redelegate",
    "background-binding-list",
    "background-binding-inspect",
    "background-binding-add",
    "background-binding-remove",
    "background-many-binding-activate",
    "background-queue-list",
    "background-queue-reissue",
    "background-queue-drop",
)


def _binding_relocation_command(
    args: argparse.Namespace, registry_path: Path
) -> dict[str, object]:
    """Headless MVR-06C relocation producer (no host path)."""

    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout(
            root=registry_path.parent,
            channel_id=args.channel,
            registry_path=registry_path,
        ),
        args.host_global_root,
        initialize_layout=False,
    )
    if args.watcher_posture == "running" and args.watcher_state_dir is None:
        raise ValueError("--watcher-posture running requires --watcher-state-dir")
    runtime.lifecycle_watcher_posture = {
        "enabled": args.watcher_posture == "running",
        "state_dir": args.watcher_state_dir,
    }
    relocated = runtime.relocate(args.vault_binding_id, Path(args.destination))
    return {
        "vault_binding_id": relocated.vault_binding_id,
        "binding_revision": relocated.extensions.get("bindingRevision"),
        "state": "relocated",
    }


def _background_command(args: argparse.Namespace) -> int:
    """Headless MVR-06A producers and the staged background-intent admin surface.

    The cutover is the only producer of the MVR-06 floor, the delegated background role,
    and the staged intent; it runs inside MVR-01B's proved stopped window. Receipts are
    redaction-safe: opaque role ids, scopes, epoch, revisions, and binding ids only --
    never a host path, credential, or binding payload.
    """

    from app.instance.background_authority import (
        BOOTSTRAP_PROVENANCES,
        BackgroundAuthorityPreflightError,
        BackgroundIntentNotReadyError,
        mvr06_floor_recorded,
        run_background_authority_cutover,
    )

    registry_path = Path(args.registry_path)
    registry = VaultRegistryStore(registry_path)
    role_store = open_background_role_store(registry_path)
    payload: dict[str, object]
    try:
        if args.command == "background-authority-cutover":
            layout = InstanceStateLayout(
                root=registry_path.parent,
                channel_id=args.channel,
                registry_path=registry_path,
            )
            layout.require_existing()
            with _deployment_admission_locked(args.host_global_root):
                with _producer_transition_locked(layout):
                    proof = json.loads(
                        args.quiescence_proof_path.read_text(encoding="utf-8")
                    )
                    _require_proved_deployment_lease(
                        host_global_root=args.host_global_root,
                        channel=args.channel,
                        nonce=proof.get("nonce"),
                    )
                    receipt = run_background_authority_cutover(
                        registry,
                        principal_store=open_local_operator_principal_store(
                            registry_path
                        ),
                        role_store=role_store,
                        delegation_provenance=BOOTSTRAP_PROVENANCES[args.bootstrap_kind],
                        _capability=local_operator_storage_capability(),
                    )
            payload = receipt.as_dict()
        elif args.command == "background-supervisor-handoff":
            from app.instance.background_supervisor import (
                run_compatibility_bridge_handoff,
            )

            layout = InstanceStateLayout(
                root=registry_path.parent,
                channel_id=args.channel,
                registry_path=registry_path,
            )
            layout.require_existing()
            with _deployment_admission_locked(args.host_global_root):
                with _producer_transition_locked(layout):
                    proof = json.loads(
                        args.quiescence_proof_path.read_text(encoding="utf-8")
                    )
                    _require_proved_deployment_lease(
                        host_global_root=args.host_global_root,
                        channel=args.channel,
                        nonce=proof.get("nonce"),
                    )
                    # Only an explicit operator root is resolved here: the init container
                    # has no vault mount, so the env bootstrap comes from durable enrollment.
                    handoff = run_compatibility_bridge_handoff(
                        registry,
                        channel_id=args.channel,
                        ownership_root=args.host_global_root,
                        legacy_bootstrap_root=(
                            Path(args.legacy_bootstrap_root)
                            if args.legacy_bootstrap_root
                            else None
                        ),
                        stopped_window_proven=True,
                        _capability=local_operator_storage_capability(),
                    )
            payload = handoff.as_dict()
        elif args.command == "background-many-binding-activate":
            from app.instance.many_binding_activation import (
                activate_many_binding_dispatch,
            )
            from app.outbox.claims import OutboxQueueAdmission

            layout = InstanceStateLayout(
                root=registry_path.parent,
                channel_id=args.channel,
                registry_path=registry_path,
            )
            layout.require_existing()
            with _deployment_admission_locked(args.host_global_root):
                with _producer_transition_locked(layout):
                    proof = json.loads(
                        args.quiescence_proof_path.read_text(encoding="utf-8")
                    )
                    # The all-process fence: every API/watcher/worker is stopped, so the
                    # MVR-06D floor commits before the first queue-state write.
                    _require_proved_deployment_lease(
                        host_global_root=args.host_global_root,
                        channel=args.channel,
                        nonce=proof.get("nonce"),
                    )
                    payload = activate_many_binding_dispatch(
                        registry,
                        queue_admission=OutboxQueueAdmission(),
                        _capability=local_operator_storage_capability(),
                    )
        elif args.command in {
            "background-queue-list",
            "background-queue-reissue",
            "background-queue-drop",
        }:
            from app.instance.background_supervisor import process_background_supervisor
            from app.outbox import claims as queue_admin
            from app.outbox.claims import OutboxQueueAdmission

            queue_admission = OutboxQueueAdmission()

            if args.command == "background-queue-list":
                payload = {
                    "quarantined": queue_admin.list_quarantined(
                        queue_admission=queue_admission
                    )
                }
            elif args.command == "background-queue-reissue":
                payload = queue_admin.reissue_quarantined_row(
                    args.row_id,
                    vault_binding_id=args.vault_binding_id,
                    supervisor=process_background_supervisor("queue-admin"),
                    queue_admission=queue_admission,
                )
            else:
                payload = queue_admin.drop_quarantined_row(
                    args.row_id,
                    reason=args.reason,
                    queue_admission=queue_admission,
                )
        elif args.command in _BINDING_RELOCATION_COMMANDS:
            payload = _binding_relocation_command(args, registry_path)
        elif args.command == "background-authority-show":
            payload = role_store.require().receipt()
        elif args.command == "background-role-revoke":
            from app.instance.background_supervisor import (
                handoff_complete,
                revoke_background_role_fenced,
            )

            if handoff_complete(registry.read_existing()):
                if args.channel is None or args.host_global_root is None:
                    raise ValueError(
                        "after the MVR-06B handoff a GOV revocation must drain the "
                        "affected lifecycles: pass --channel and --host-global-root"
                    )
                payload = revoke_background_role_fenced(
                    registry=registry,
                    role_store=role_store,
                    ownership_root=args.host_global_root,
                    channel_id=args.channel,
                    _capability=local_operator_storage_capability(),
                ).receipt()
            else:
                payload = role_store.revoke(
                    _capability=local_operator_storage_capability()
                ).receipt()
        elif args.command == "background-role-redelegate":
            payload = role_store.redelegate(
                delegator=open_local_operator_principal_store(registry_path).require(),
                floor_guard=lambda: mvr06_floor_recorded(registry.read_existing()),
                _capability=local_operator_storage_capability(),
            ).receipt()
        else:
            service = open_background_intent_admin_service(registry_path)
            if args.command == "background-binding-list":
                payload = service.list()
            elif args.command == "background-binding-inspect":
                payload = service.inspect(args.vault_binding_id)
            elif args.command == "background-binding-add":
                payload = service.add(args.vault_binding_id)
            else:
                payload = service.remove(args.vault_binding_id)
    except BackgroundIntentNotReadyError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "consumer": args.consumer,
                    "error": BackgroundIntentNotReadyError.error_code,
                    "detail": str(exc),
                },
                sort_keys=True,
            )
        )
        return 2
    except (BackgroundAuthorityPreflightError, RegistryError, OSError, ValueError) as exc:
        detail: dict[str, object] = {
            "ok": False,
            "consumer": args.consumer,
            "error": str(exc),
        }
        action = getattr(exc, "provisioning_action", None)
        if action:
            detail["provisioning_action"] = action
        print(json.dumps(detail, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, "consumer": args.consumer, **payload}, sort_keys=True))
    return 0


DIMENSION_COMMANDS = (
    "dimension-list",
    "dimension-create",
    "dimension-rename",
    "dimension-set-members",
    "dimension-remove-member",
    "dimension-delete",
    "dimension-resolve",
    "dimension-recover-malformed",
)


def _dimension_command(args: argparse.Namespace) -> int:
    """Headless MVR-04 administration through the same service the API uses.

    Prints only the redacted receipt: dimension identity, display metadata, ordered opaque
    member ids, and revisions. No content-root path or other raw binding payload leaves the
    instance through this surface.

    `dimension-resolve` is the one command that authorizes: it resolves the principal from
    the same delegated-role record the API uses and asks GOV about every member
    independently, all-or-nothing. It is deliberately not a variant of `dimension-list`.
    """

    from app.instance.active_context_service import (
        ACTION_DIMENSION_RESOLVE,
        PERMISSION_SELECTION_MANAGE,
        WRITE_CLASS_READ,
        build_authorizer,
        resolve_principal,
    )
    from app.instance.vault_dimensions import VaultDimensionError

    registry_path = Path(args.registry_path)
    service = open_vault_dimension_service(registry_path)
    try:
        if args.command == "dimension-list":
            payload: dict[str, object] = {
                "dimensions": [
                    dimension.redacted() for dimension in service.list()
                ]
            }
        elif args.command == "dimension-resolve":
            record = open_local_operator_principal_store(registry_path).require()
            snapshot = service.store.load()
            resolution = service.resolve(
                args.dimension_id,
                # The headless CLI runs on the instance host, so its subject is the
                # loopback-local delegated role -- resolved from the same durable record
                # the API path uses, never invented here.
                principal=resolve_principal(record, "trusted_loopback"),
                action=ACTION_DIMENSION_RESOLVE,
                write_class=WRITE_CLASS_READ,
                required_permission=PERMISSION_SELECTION_MANAGE,
                authorizer=build_authorizer(snapshot),
                snapshot=snapshot,
            )
            payload = {
                **resolution.redacted(),
                "members": [
                    {
                        "vault_binding_id": member.vault_binding_id,
                        "binding_revision": member.binding_revision,
                        "authorization_epoch": member.authorization_epoch,
                        "vault_id": member.vault_id,
                        "local_instance_id": member.local_instance_id,
                    }
                    for member in resolution.members
                ],
            }
        elif args.command == "dimension-recover-malformed":
            payload = service.recover_malformed_dimensions(
                expected_registry_revision=args.expected_registry_revision
            ).as_dict()
        elif args.command == "dimension-create":
            payload = service.create(
                args.dimension_id,
                display_name=args.display_name,
                members=args.vault_binding_id or [],
            ).as_dict()
        elif args.command == "dimension-rename":
            payload = service.rename(
                args.dimension_id, display_name=args.display_name
            ).as_dict()
        elif args.command == "dimension-set-members":
            payload = service.set_members(
                args.dimension_id, args.vault_binding_id or []
            ).as_dict()
        elif args.command == "dimension-remove-member":
            payload = service.remove_member(
                args.dimension_id, args.vault_binding_id_value
            ).as_dict()
        else:
            payload = service.delete(args.dimension_id).as_dict()
    except (VaultDimensionError, PrincipalPreflightError, RegistryError) as exc:
        print(
            json.dumps(
                {"ok": False, "consumer": args.consumer, "error": str(exc)},
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps({"ok": True, "consumer": args.consumer, **payload}, sort_keys=True))
    return 0


PRINCIPAL_COMMANDS = (
    "principal-show",
    "principal-record-floor",
    "principal-cutover",
    "principal-verify-cutover-clean-failure",
    "principal-bootstrap",
    "principal-rotate-credential",
    "principal-add-role",
    "principal-add-subject",
    "principal-revoke-subject",
    "principal-export-auth-state",
    "principal-roll-forward",
)

_PRINCIPAL_CUTOVER_CLEAN_FAILURE_SCHEMA = (
    "agentic-pkm.principal-cutover-clean-failure.v1"
)


def _principal_cutover_receipt_path(
    *, host_global_root: Path, receipt_path: Path, attempt_id: str
) -> Path:
    """Resolve one private attempt receipt without permitting path injection."""

    if re.fullmatch(r"[0-9a-f]{32}", attempt_id) is None:
        raise RegistryError("principal cutover attempt id is invalid")
    root = host_global_root.resolve(strict=True)
    path = receipt_path.resolve(strict=False)
    if (
        path.parent != root
        or path.name != f"principal-cutover-clean-failure-{attempt_id}.json"
    ):
        raise RegistryError(
            "principal cutover clean-failure receipt path is invalid"
        )
    return path


def _verify_principal_cutover_clean_failure(args: argparse.Namespace) -> int:
    """Consume an authenticated clean-failure receipt for this stopped attempt."""

    from app.instance.principal_fence import principal_floor_recorded

    root = Path(args.host_global_root)
    receipt_path = _principal_cutover_receipt_path(
        host_global_root=root,
        receipt_path=Path(args.clean_failure_receipt_path),
        attempt_id=args.attempt_id,
    )
    metadata = receipt_path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o777 != 0o600
    ):
        raise RegistryError("principal cutover receipt is unsafe")
    document = json.loads(receipt_path.read_text(encoding="utf-8"))
    payload = document.get("payload") if isinstance(document, dict) else None
    authentication = (
        document.get("authentication") if isinstance(document, dict) else None
    )
    if not isinstance(payload, dict) or not isinstance(authentication, dict):
        raise RegistryError("principal cutover receipt is invalid")

    proof = json.loads(Path(args.quiescence_proof_path).read_text(encoding="utf-8"))
    lease = _require_proved_deployment_lease(
        host_global_root=root,
        channel=args.channel,
        nonce=proof.get("nonce"),
    )
    expected = {
        "schema": _PRINCIPAL_CUTOVER_CLEAN_FAILURE_SCHEMA,
        "channel_id": args.channel,
        "deployment_nonce": lease["nonce"],
        "attempt_id": args.attempt_id,
        "outcome": "clean_failure",
        "floor_recorded": False,
        "role_recorded": False,
    }
    if any(payload.get(key) != value for key, value in expected.items()):
        raise RegistryError("principal cutover receipt binding is invalid")
    floor_advanced = payload.get("floor_advanced")
    floor_revision = payload.get("floor_registry_revision")
    result_revision = payload.get("result_registry_revision")
    if (
        type(floor_advanced) is not bool
        or not isinstance(result_revision, int)
        or isinstance(result_revision, bool)
        or (
            floor_advanced
            and (
                not isinstance(floor_revision, int)
                or isinstance(floor_revision, bool)
                or result_revision <= floor_revision
            )
        )
        or (not floor_advanced and floor_revision is not None)
    ):
        raise RegistryError("principal cutover receipt revisions are invalid")

    ledger = OwnershipLedger(root)
    ledger.verify_principal_cutover_receipt(
        payload,
        authentication,
        _capability=local_operator_storage_capability(),  # type: ignore[arg-type]
    )
    registry = VaultRegistryStore(Path(args.registry_path))
    store = open_local_operator_principal_store(Path(args.registry_path))
    with store.cutover_lock():
        if store.load() is not None or principal_floor_recorded(registry):
            raise RegistryError(
                "principal cutover clean-failure state is no longer current"
            )
        if registry.load().revision != result_revision:
            raise RegistryError(
                "principal cutover clean-failure revision is stale"
            )
        receipt_path.unlink()
    print(json.dumps({"ok": True, "clean_failure_verified": True}, sort_keys=True))
    return 0


def _read_credential(args: argparse.Namespace) -> str | None:
    """Resolve the credential without ever putting it on the command line.

    `argv` is world-readable on Linux (`/proc/<pid>/cmdline`) and lands in shell history, so
    a `--credential <key>` flag would be a credential-durability defect in the very slice
    that exists to stop credentials from leaking. The credential comes from the process
    environment the server already reads (`API_KEY`), or from stdin for an explicit
    rotation.
    """

    if getattr(args, "credential_stdin", False):
        value = sys.stdin.read().strip()
        return value or None
    from app.settings import settings

    return settings.api_key


def _require_proved_deployment_lease(
    *, host_global_root: Path, channel: str, nonce: object
) -> dict[str, object]:
    """Assert the MVR-01B stopped window is live, proved, and bound to this deployment.

    Reuses the same lease shape MVR-01C's roll-forward requires rather than a weaker
    inline check: schema, channel, proved phase, matching nonce, a stopped-consumer
    attestation, and the bound inventory digest all have to line up. A weaker check would
    let the floor be recorded outside any stopped window at all.
    """

    from app.instance.principal_fence import PrincipalFenceError

    def _refuse() -> PrincipalFenceError:
        return PrincipalFenceError(
            "the principal floor requires the proved deployment lease for this channel",
            provisioning_action=(
                "run the principal cutover inside the stopped deployment window, after "
                "deployment-prove and before deployment-finish"
            ),
        )

    try:
        lease = _read_deployment_lease(Path(host_global_root))
    except (OSError, ValueError, InstanceStatePreflightError, RegistryError) as error:
        # No window was ever opened, or its lease is unreadable/unsafe. Either way the
        # floor must not be recorded: a live instance with every auth producer running is
        # exactly the state the fence exists to exclude.
        raise _refuse() from error
    if (
        lease.get("schema") != _DEPLOYMENT_LEASE_SCHEMA
        or lease.get("channel_id") != channel
        or lease.get("phase") != "proved"
        or lease.get("nonce") != nonce
        or not lease.get("all_consumers_stopped")
        or not str(lease.get("inventory_digest") or "").strip()
        or not isinstance(lease.get("controller"), dict)
    ):
        raise _refuse()
    return lease


def _principal_command(args: argparse.Namespace) -> int:
    """Headless MVR-03 delegated-role producers.

    This is the CLI half of the "production API and CLI resolve the same record"
    requirement: it opens the same private store the API router opens, through the
    same sanctioned factory. It is also the **only** producer path for the
    `minimum_runtime_principal` floor, the governed role/subject commands, and the
    roll-forward export — an invariant with no producer is a latent outage
    (`AGENTS.md :: Required rules`, invariant -> producers).

    Every receipt is redaction-safe: opaque role id, bound subjects, revision, and
    provenance. It never prints the credential, the credential fingerprint, or the
    record's filesystem path.
    """

    from app.instance.active_context_service import current_auth_posture
    from app.instance.local_operator_principal import (
        PrincipalPreflightError,
        preflight_auth_posture,
        verify_credential,
    )
    from app.instance.principal_fence import (
        PrincipalFenceError,
        PrincipalFloorCompensationError,
        compensate_principal_floor,
        inventory_from_quiescence,
        principal_floor_recorded,
        record_principal_floor,
    )

    if args.command == "principal-verify-cutover-clean-failure":
        try:
            return _verify_principal_cutover_clean_failure(args)
        except (OSError, ValueError, LedgerError, PrincipalPreflightError, RegistryError):
            print(
                json.dumps(
                    {"ok": False, "error": "principal cutover receipt is not current"},
                    sort_keys=True,
                )
            )
            return 1

    registry_path = Path(args.registry_path)
    registry = VaultRegistryStore(registry_path)
    store = open_local_operator_principal_store(registry_path)
    extra: dict[str, object] = {}
    try:
        floor_write = None
        inventory = None
        posture = None
        subjects = None
        proof = None
        if args.command in {"principal-record-floor", "principal-cutover"}:
            # Runs INSIDE MVR-01B's existing stopped window, after `deployment-prove`, with
            # the compose policy mounted read-only -- the same shape as
            # `authority-cutover`. It consumes that window's proof rather than inventing a
            # second drain/probe mechanism (and rather than depending on a file no producer
            # writes). The runtime image has no repo checkout, so the compose source is an
            # explicit mounted path, never derived from `__file__`.
            proof = json.loads(
                Path(args.quiescence_proof_path).read_text(encoding="utf-8")
            )
            owners = json.loads(Path(args.inventory_path).read_text(encoding="utf-8"))
            _require_proved_deployment_lease(
                host_global_root=Path(args.host_global_root),
                channel=args.channel,
                nonce=proof.get("nonce"),
            )
            # Preflight the posture `principal-bootstrap` will use, BEFORE the floor is
            # recorded. Recording the floor is irreversible for rollback purposes, so a
            # deployment that records it and then fails to write the role would leave the
            # instance fenced, rollback-blocked, and principal-less. Refusing here makes
            # that ordering unreachable rather than merely unlikely.
            posture = current_auth_posture(
                loopback_listener_proven=args.loopback_listener
            )
            subjects = preflight_auth_posture(posture)
            inventory = inventory_from_quiescence(
                channel_id=args.channel,
                quiescence_proof=proof,
                legacy_owner_inventory=owners,
                compose_path=Path(args.compose_base),
                repo_root=Path(args.native_producer_root),
            )
            try:
                floor_write = record_principal_floor(
                    registry,
                    inventory=inventory,
                    _capability=local_operator_storage_capability(),
                )
            except (OSError, RegistryError) as error:
                if args.command == "principal-cutover":
                    # Once the registry mutation starts, an unreadable outcome is not an
                    # ordinary preflight failure: preserve the stopped lease because the
                    # floor may be durable even though no receipt could be returned.
                    raise PrincipalFloorCompensationError(
                        "principal floor write outcome is ambiguous",
                        provisioning_action=(
                            "keep the deployment stopped and inspect principal state"
                        ),
                    ) from error
                raise
            if args.command == "principal-record-floor":
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "consumer": args.consumer,
                            "floor_recorded": True,
                            "floor_advanced": floor_write.advanced,
                            "registry_revision": floor_write.snapshot.revision,
                            "fenced_producers": len(inventory.producers),
                        },
                        sort_keys=True,
                    )
                )
                return 0
        if args.command == "principal-show":
            record = store.require()
        elif args.command in {"principal-bootstrap", "principal-cutover"}:
            # The posture is read from server configuration, not asserted by flags, so the
            # bound subjects match what the request path will actually admit.
            if posture is None:
                posture = current_auth_posture(
                    loopback_listener_proven=args.loopback_listener,
                )
            provenance = posture.migration_provenance(
                existing_install=args.existing_install
            )
            compensation_enabled = args.command == "principal-cutover"
            if compensation_enabled:
                assert floor_write is not None
                assert proof is not None

                def _require_same_cutover_authority() -> None:
                    """Re-prove this process's stopped lease before either mutation."""

                    try:
                        current_proof = json.loads(
                            Path(args.quiescence_proof_path).read_text(encoding="utf-8")
                        )
                        _require_proved_deployment_lease(
                            host_global_root=Path(args.host_global_root),
                            channel=args.channel,
                            nonce=current_proof.get("nonce"),
                        )
                        if current_proof.get("nonce") != proof.get("nonce"):
                            raise PrincipalFloorCompensationError(
                                "principal cutover lease changed after the floor write",
                                provisioning_action=(
                                    "keep the deployment stopped and inspect principal state"
                                ),
                            )
                    except (
                        OSError,
                        ValueError,
                        PrincipalFenceError,
                        RegistryError,
                    ) as error:
                        raise PrincipalFloorCompensationError(
                            "principal cutover cannot re-prove its stopped deployment window",
                            provisioning_action=(
                                "keep the deployment stopped and restore its proved lease before retrying"
                            ),
                        ) from error

                _require_same_cutover_authority()
                try:
                    if registry.load().revision != floor_write.snapshot.revision:
                        raise PrincipalFloorCompensationError(
                            "principal state changed between floor and bootstrap",
                            provisioning_action=(
                                "keep the deployment stopped and inspect principal state"
                            ),
                        )
                except (OSError, ValueError, PrincipalFenceError, RegistryError) as error:
                    raise PrincipalFloorCompensationError(
                        "principal cutover cannot re-prove its stopped deployment window",
                        provisioning_action=(
                            "keep the deployment stopped and restore its proved lease before retrying"
                        ),
                    ) from error
            if subjects is None:
                subjects = preflight_auth_posture(posture)
            try:
                record = store.bootstrap(
                    credential=posture.credential,
                    subjects=subjects,
                    migration_provenance=provenance,
                    floor_guard=lambda: principal_floor_recorded(registry),
                    _capability=local_operator_storage_capability(),
                )
            except Exception as bootstrap_error:
                if not compensation_enabled:
                    raise
                # Serialize the post-failure role read and compensation with bootstrap's
                # floor guard + first-role write. Either bootstrap commits first and this
                # path preserves its floor, or compensation completes first and a waiting
                # bootstrap re-samples the missing floor and refuses to write.
                with store.cutover_lock():
                    try:
                        committed = store.load()
                    except (OSError, PrincipalPreflightError, RegistryError) as state_error:
                        raise PrincipalFloorCompensationError(
                            "bootstrap failed with ambiguous delegated-role state",
                            provisioning_action=(
                                "keep the deployment stopped and inspect the private principal record"
                            ),
                        ) from state_error
                    if committed is not None:
                        credential_matches = (
                            verify_credential(
                                committed.credential_fingerprint, posture.credential
                            )
                            if posture.credential
                            else committed.credential_fingerprint is None
                        )
                        if (
                            credential_matches
                            and committed.subjects == subjects
                            and committed.migration_provenance == provenance
                        ):
                            # Atomic persistence won before a later bootstrap step raised. Never
                            # lower the floor beneath that role and never misreport the raised
                            # bootstrap as success: preserve the stopped fence for a clean retry.
                            raise PrincipalFloorCompensationError(
                                "bootstrap reported failure after matching delegated-role state became durable",
                                provisioning_action=(
                                    "keep the deployment stopped and retry the idempotent bootstrap"
                                ),
                            ) from bootstrap_error
                        raise PrincipalFloorCompensationError(
                            "bootstrap failed after different delegated-role state became durable",
                            provisioning_action=(
                                "keep the deployment stopped and reconcile principal state"
                            ),
                        ) from bootstrap_error

                    assert floor_write is not None
                    if not floor_write.advanced:
                        raise PrincipalFloorCompensationError(
                            "bootstrap failed while a pre-existing principal floor remained active",
                            provisioning_action=(
                                "keep the deployment stopped and reconcile principal state"
                            ),
                        ) from bootstrap_error
                    try:
                        # Lease recheck, role absence, and compensation remain one
                        # principal-lock-serialized decision.
                        _require_same_cutover_authority()
                        compensate_principal_floor(
                            registry,
                            channel_id=args.channel,
                            expected_registry_revision=floor_write.snapshot.revision,
                            _capability=local_operator_storage_capability(),
                        )
                    except Exception as compensation_error:
                        raise PrincipalFloorCompensationError(
                            "bootstrap failed and the principal floor could not be compensated",
                            provisioning_action=(
                                "keep the deployment stopped and repair the cutover before retrying"
                            ),
                        ) from compensation_error
                if isinstance(
                    bootstrap_error,
                    (PrincipalPreflightError, CapabilityNotReadyError),
                ):
                    raise bootstrap_error
                raise PrincipalPreflightError(
                    "principal bootstrap failed before role persistence and the floor was compensated",
                    provisioning_action=(
                        "repair the bootstrap producer, then retry the cutover"
                    ),
                ) from bootstrap_error
            if compensation_enabled:
                assert floor_write is not None
                assert inventory is not None
                extra = {
                    "floor_recorded": True,
                    "floor_advanced": floor_write.advanced,
                    "floor_registry_revision": floor_write.snapshot.revision,
                    "fenced_producers": len(inventory.producers),
                }
        elif args.command == "principal-rotate-credential":
            record = store.rotate_credential(
                credential=_read_credential(args),
                _capability=local_operator_storage_capability(),
            )
        elif args.command == "principal-add-role":
            record, added = store.add_role(
                kind="human" if args.kind == "human" else "agent",
                label=args.label,
                _capability=local_operator_storage_capability(),
            )
            extra = {"added_role_id": added.role_id, "added_role_kind": added.kind}
        elif args.command == "principal-export-auth-state":
            # The export is the PRIOR IMAGE's final credential/auth revision, which is the
            # configured #2223 credential at stopped-window time -- not the delegated-role
            # record's own fingerprint. Exporting the record back at itself would make the
            # reconcile branch a permanent no-op and the rotation-reconciliation path dead.
            record = store.require()
            configured = _read_credential(args)
            store.export_final_auth_state(
                credential=configured,
                fork_revision=record.revision,
                _capability=local_operator_storage_capability(),
            )
            extra = {
                "exported_fork_revision": record.revision,
                "exported_credential_bound": configured is not None,
            }
        elif args.command == "principal-add-subject":
            record = store.add_subject(
                args.subject,  # type: ignore[arg-type]
                _capability=local_operator_storage_capability(),
            )
            extra = {"added_subject": args.subject}
        elif args.command == "principal-revoke-subject":
            record = store.revoke_subject(
                args.subject,  # type: ignore[arg-type]
                _capability=local_operator_storage_capability(),
            )
            extra = {"revoked_subject": args.subject}
        else:
            record = store.reconcile_roll_forward(
                _capability=local_operator_storage_capability(),
            )
    except PrincipalFloorCompensationError as exc:
        print(
            json.dumps(
                {"ok": False, "consumer": args.consumer, "error": str(exc)},
                sort_keys=True,
            )
        )
        # Preserve the proved deployment fence for governed repair when role/floor
        # state is ambiguous or compensation itself could not be proven.
        return 75
    except (PrincipalFenceError, PrincipalPreflightError, CapabilityNotReadyError) as exc:
        exit_code = 1
        if args.command == "principal-cutover":
            try:
                if principal_floor_recorded(registry):
                    exit_code = 75
            except (OSError, PrincipalPreflightError, RegistryError):
                exit_code = 75
            if exit_code == 1:
                try:
                    assert proof is not None
                    receipt_path = _principal_cutover_receipt_path(
                        host_global_root=Path(args.host_global_root),
                        receipt_path=Path(args.clean_failure_receipt_path),
                        attempt_id=args.attempt_id,
                    )
                    with store.cutover_lock():
                        if store.load() is not None or principal_floor_recorded(registry):
                            raise PrincipalFloorCompensationError(
                                "principal clean-failure state became ambiguous",
                                provisioning_action=(
                                    "keep the deployment stopped and inspect principal state"
                                ),
                            )
                        result_revision = registry.load().revision
                        floor_revision = (
                            floor_write.snapshot.revision
                            if floor_write is not None and floor_write.advanced
                            else None
                        )
                        payload: dict[str, object] = {
                            "schema": _PRINCIPAL_CUTOVER_CLEAN_FAILURE_SCHEMA,
                            "channel_id": args.channel,
                            "deployment_nonce": proof["nonce"],
                            "attempt_id": args.attempt_id,
                            "outcome": "clean_failure",
                            "floor_advanced": bool(
                                floor_write is not None and floor_write.advanced
                            ),
                            "floor_registry_revision": floor_revision,
                            "result_registry_revision": result_revision,
                            "floor_recorded": False,
                            "role_recorded": False,
                        }
                        authentication = OwnershipLedger(
                            Path(args.host_global_root)
                        ).authenticate_principal_cutover_receipt(
                            payload,
                            _capability=local_operator_storage_capability(),  # type: ignore[arg-type]
                        )
                        _write_private_json(
                            receipt_path,
                            {"payload": payload, "authentication": authentication},
                        )
                except (
                    OSError,
                    ValueError,
                    LedgerError,
                    PrincipalFloorCompensationError,
                    PrincipalPreflightError,
                    RegistryError,
                ):
                    exit_code = 75
        print(
            json.dumps(
                {"ok": False, "consumer": args.consumer, "error": str(exc)},
                sort_keys=True,
            )
        )
        return exit_code
    except (OSError, ValueError, RegistryError):
        if args.command != "principal-cutover":
            raise
        print(
            json.dumps(
                {
                    "ok": False,
                    "consumer": args.consumer,
                    "error": "principal cutover state is ambiguous; keep the deployment stopped",
                },
                sort_keys=True,
            )
        )
        return 75
    print(
        json.dumps(
            {
                "ok": True,
                "consumer": args.consumer,
                "local_operator_role_id": record.local_operator_role_id,
                "principal_kind": "delegated_operator_role",
                "revision": record.revision,
                "subjects": list(record.subjects),
                "migration_provenance": record.migration_provenance,
                "credential_bound": record.credential_fingerprint is not None,
                **extra,
            },
            sort_keys=True,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    from app.instance.legacy_owner_recovery import _TestPreparationRefusal
    arguments = sys.argv[1:] if argv is None else argv
    try:
        return _main(arguments)
    except _TestPreparationRefusal:
        if arguments and arguments[0] in {"deployment-begin", "deployment-prove", "deployment-release"}:
            print(json.dumps({"channel": "test", "outcome": "refused", "prepared": False}))
            return 1
        raise


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("deployment-initialize-dormant-ownership", "deployment-bind-owner-proof", "deployment-qualify-native"):
        explicit_test = subparsers.add_parser(name)
        explicit_test.add_argument("--channel", required=True)
        explicit_test.add_argument("--instance-state-root", type=Path, required=True)
        explicit_test.add_argument("--host-global-root", type=Path, required=True)
        if name == "deployment-qualify-native":
            explicit_test.add_argument("--source-root", type=Path, required=True)
            explicit_test.add_argument("--expected-revision", required=True)
            explicit_test.add_argument("--controller-pid", type=int, required=True)
            explicit_test.add_argument("--controller-start-token", required=True)
            explicit_test.add_argument("--runtime-uid", type=int, required=True)
            explicit_test.add_argument("--runtime-gid", type=int, required=True)
            explicit_test.add_argument("--native-launcher", type=Path)
        else:
            explicit_test.add_argument("--owner-receipt-path", type=Path, required=True)
            explicit_test.add_argument("--expected-owner-receipt-sha256", required=True)
            explicit_test.add_argument("--quiescence-proof-path", type=Path, required=True)
        if name == "deployment-initialize-dormant-ownership":
            explicit_test.add_argument("--vault-binding-id", required=True)
            explicit_test.add_argument("--expected-registry-sha256", required=True)
            explicit_test.add_argument("--backup-root", type=Path, required=True)
            explicit_test.add_argument("--acknowledge-new-ownership-epoch", action="store_true")
    reconstruct = subparsers.add_parser(
        "deployment-reconstruct-missing-test-instance-state"
    )
    reconstruct.add_argument("--channel", required=True)
    reconstruct.add_argument("--instance-state-root", type=Path, required=True)
    reconstruct.add_argument("--host-global-root", type=Path, required=True)
    reconstruct.add_argument("--recovery-receipt-path", type=Path, required=True)
    reconstruct.add_argument("--failed-operation-id", required=True)
    reconstruct.add_argument("--candidate-revision", required=True)
    reconstruct.add_argument("--candidate-image-digest", required=True)
    reconstruct.add_argument("--authority-binding-id", required=True)
    reconstruct.add_argument("--authority-root", required=True)
    reconstruct.add_argument("--authority-ownership-root", required=True)
    reconstruct.add_argument("--authority-ownership-mount-root")
    reconstruct.add_argument("--owner-receipt-path", type=Path, required=True)
    reconstruct.add_argument("--expected-owner-receipt-sha256", required=True)
    reconstruct.add_argument("--quiescence-proof-path", type=Path, required=True)
    reconstruct.add_argument("--expected-quiescence-proof-sha256", required=True)
    reconstruct.add_argument("--expected-ledger-sha256", required=True)
    reconstruct.add_argument("--source-operation-id", required=True)
    recovery_preflight = subparsers.add_parser(
        "deployment-preflight-missing-test-instance-state-recovery"
    )
    recovery_preflight.add_argument("--host-global-root", type=Path, required=True)
    recovery_preflight.add_argument("--authority-binding-id", required=True)
    recovery_preflight.add_argument("--authority-root", required=True)
    recovery_preflight.add_argument("--owner-receipt-path", type=Path, required=True)
    recovery_preflight.add_argument("--expected-owner-receipt-sha256", required=True)
    recovery_preflight.add_argument("--quiescence-proof-path", type=Path, required=True)
    recovery_preflight.add_argument("--expected-quiescence-proof-sha256", required=True)
    recovery_preflight.add_argument("--expected-ledger-sha256")
    read = subparsers.add_parser("read-revision")
    read.add_argument("--registry-path", type=Path, required=True)
    read.add_argument("--consumer", required=True)
    preflight = subparsers.add_parser("preflight")
    preflight.add_argument("--channel", required=True)
    preflight.add_argument("--instance-state-root", type=Path, required=True)
    preflight.add_argument("--host-global-root", type=Path, required=True)
    preflight.add_argument("--consumer", required=True)
    scalar = subparsers.add_parser("scalar-rollback-preflight")
    scalar.add_argument("--channel", required=True)
    scalar.add_argument("--registry-path", type=Path, required=True)
    scalar.add_argument("--host-global-root", type=Path, required=True)
    scalar.add_argument("--rollback-vault-binding-id", required=True)
    scalar.add_argument("--legacy-path", type=Path, required=True)
    scalar.add_argument("--selected-root", type=Path, required=True)
    scalar.add_argument("--compose-base", type=Path, required=True)
    scalar.add_argument("--compose-overlay", type=Path, required=True)
    scalar.add_argument("--gateway-config", type=Path, required=True)
    scalar.add_argument("--native-launcher", type=Path, required=True)
    roll_forward = subparsers.add_parser("scalar-rollback-roll-forward")
    roll_forward.add_argument("--channel", required=True)
    roll_forward.add_argument("--instance-state-root", type=Path, required=True)
    roll_forward.add_argument("--host-global-root", type=Path, required=True)
    roll_forward.add_argument("--legacy-path", type=Path, required=True)
    roll_forward.add_argument("--inventory-path", type=Path, required=True)
    roll_forward.add_argument(
        "--quiescence-proof-path",
        type=Path,
        required=True,
    )
    activate = subparsers.add_parser("authority-cutover")
    activate.add_argument("--channel", required=True)
    activate.add_argument("--instance-state-root", type=Path, required=True)
    activate.add_argument("--host-global-root", type=Path, required=True)
    activate.add_argument("--rollback-vault-binding-id", required=True)
    activate.add_argument("--selected-root", type=Path, required=True)
    activate.add_argument("--compose-base", type=Path, required=True)
    activate.add_argument("--compose-overlay", type=Path, required=True)
    activate.add_argument("--gateway-config", type=Path, required=True)
    activate.add_argument("--native-launcher", type=Path, required=True)
    activate.add_argument("--inventory-path", type=Path, required=True)
    activate.add_argument("--quiescence-proof-path", type=Path, required=True)
    begin = subparsers.add_parser("deployment-begin")
    begin.add_argument("--channel", required=True)
    begin.add_argument("--instance-state-root", type=Path, required=True)
    begin.add_argument("--host-global-root", type=Path, required=True)
    begin.add_argument("--legacy-path", type=Path, required=True)
    begin.add_argument("--controller-pid", type=int, required=True)
    begin.add_argument("--controller-start-token", required=True)
    begin.add_argument("--native-source-root", type=Path)
    begin.add_argument("--native-source-revision")
    begin.add_argument("--native-launcher", type=Path)
    begin.add_argument("--expected-native-context-sha256")
    finish = subparsers.add_parser("deployment-finish")
    finish.add_argument("--channel", required=True)
    finish.add_argument("--instance-state-root", type=Path, required=True)
    finish.add_argument("--host-global-root", type=Path, required=True)
    finish.add_argument("--legacy-path", type=Path, required=True)
    finish.add_argument("--inventory-path", type=Path, required=True)
    finish.add_argument("--backup-root", type=Path, required=True)
    finish.add_argument("--restore-root", type=Path)
    finish.add_argument("--quiescence-proof-path", type=Path, required=True)
    release = subparsers.add_parser("deployment-release")
    release.add_argument("--channel", required=True)
    release.add_argument("--host-global-root", type=Path, required=True)
    release.add_argument("--controller-pid", type=int, required=True)
    release.add_argument("--controller-start-token", required=True)
    recover = subparsers.add_parser("deployment-recover-lost-lease")
    recover.add_argument("--channel", required=True)
    recover.add_argument("--instance-state-root", type=Path, required=True)
    recover.add_argument("--host-global-root", type=Path, required=True)
    recover.add_argument("--backup-root", type=Path, required=True)
    recover.add_argument("--quiescence-proof-path", type=Path, required=True)
    recover.add_argument("--owner-receipt-path", type=Path, required=True)
    recover.add_argument("--vault-binding-id", required=True)
    reattest = subparsers.add_parser("deployment-reattest-legacy-owner")
    reattest.add_argument("--channel", required=True)
    reattest.add_argument("--instance-state-root", type=Path, required=True)
    reattest.add_argument("--host-global-root", type=Path, required=True)
    reattest.add_argument("--backup-root", type=Path, required=True)
    reattest.add_argument("--quiescence-proof-path", type=Path, required=True)
    reattest.add_argument("--owner-receipt-path", type=Path, required=True)
    reattest.add_argument("--vault-binding-id", required=True)
    reattest.add_argument("--expected-ledger-sha256", required=True)
    reattest.add_argument("--expected-registry-sha256", required=True)
    reattest.add_argument("--acknowledge-new-ownership-epoch", action="store_true")
    prove = subparsers.add_parser("deployment-prove")
    prove.add_argument("--channel", required=True)
    prove.add_argument("--host-global-root", type=Path, required=True)
    prove.add_argument("--inventory-path", type=Path, required=True)
    mvr05_floor = subparsers.add_parser("mvr05-record-floor")
    mvr05_floor.add_argument("--channel", required=True)
    mvr05_floor.add_argument("--registry-path", type=Path, required=True)
    mvr05_floor.add_argument("--host-global-root", type=Path, required=True)
    mvr05_floor.add_argument("--legacy-path", type=Path, required=True)
    mvr05_floor.add_argument("--inventory-path", type=Path, required=True)
    mvr05_floor.add_argument("--inventory-sha256", required=True)
    mvr05_floor.add_argument("--quiescence-proof-path", type=Path, required=True)
    mvr05_floor.add_argument("--fence-plan", type=Path, required=True)
    rebind_install = subparsers.add_parser("settings-rebind-install-dormant")
    rebind_install.add_argument("--channel", required=True)
    rebind_install.add_argument("--registry-path", type=Path, required=True)
    rebind_install.add_argument("--host-global-root", type=Path, required=True)
    rebind_install.add_argument(
        "--quiescence-proof-path", type=Path, required=True
    )
    rebind_no_lifecycle = subparsers.add_parser("settings-rebind-no-lifecycle")
    rebind_no_lifecycle.add_argument("--registry-path", type=Path, required=True)
    rebind_no_lifecycle.add_argument(
        "--check-only",
        action="store_true",
        help="Read the durable phase without changing it",
    )
    for name in ("default-vault-get", "default-vault-set", "default-vault-clear"):
        command = subparsers.add_parser(name)
        command.add_argument("--registry-path", type=Path, required=True)
        # `--consumer` mirrors `read-revision`: it names which enabled registry
        # consumer is asking, so a cross-process durability check can prove each
        # one resolved the same default rather than repeating one identical call.
        command.add_argument("--consumer", default=None)
        if name == "default-vault-set":
            command.add_argument("--vault-binding-id", required=True)
    for name in DIMENSION_COMMANDS:
        command = subparsers.add_parser(name)
        command.add_argument("--registry-path", type=Path, required=True)
        command.add_argument("--consumer", default=None)
        if name not in {"dimension-list", "dimension-recover-malformed"}:
            command.add_argument("--dimension-id", required=True)
        if name in {"dimension-create", "dimension-rename"}:
            command.add_argument("--display-name", required=True)
        if name in {"dimension-create", "dimension-set-members"}:
            # Repeatable and order-preserving: membership order is the operator's stated
            # order and is stored exactly as given.
            command.add_argument("--vault-binding-id", action="append", default=[])
        if name == "dimension-remove-member":
            command.add_argument("--vault-binding-id-value", required=True)
        if name == "dimension-recover-malformed":
            command.add_argument("--expected-registry-revision", type=int, required=True)
    for name in BACKGROUND_COMMANDS:
        command = subparsers.add_parser(name)
        command.add_argument("--registry-path", type=Path, required=True)
        command.add_argument("--consumer", default=None)
        if name == "background-authority-cutover":
            command.add_argument("--channel", required=True)
            command.add_argument("--host-global-root", type=Path, required=True)
            command.add_argument("--quiescence-proof-path", type=Path, required=True)
            command.add_argument(
                "--bootstrap-kind",
                choices=("existing-install", "channel", "native"),
                required=True,
            )
        if name == "background-supervisor-handoff":
            command.add_argument("--channel", required=True)
            command.add_argument("--host-global-root", type=Path, required=True)
            command.add_argument("--quiescence-proof-path", type=Path, required=True)
            command.add_argument("--legacy-bootstrap-root", default=None)
        if name in _BINDING_RELOCATION_COMMANDS:
            command.add_argument("--channel", required=True)
            command.add_argument("--host-global-root", type=Path, required=True)
            command.add_argument("--watcher-posture", choices=("running", "absent"), required=True)
            command.add_argument("--watcher-state-dir", type=Path, default=None)
        if name == "binding-relocate":
            command.add_argument("--vault-binding-id", required=True)
            command.add_argument("--destination", required=True)
        if name == "background-many-binding-activate":
            command.add_argument("--channel", required=True)
            command.add_argument("--host-global-root", type=Path, required=True)
            command.add_argument("--quiescence-proof-path", type=Path, required=True)
        if name == "background-queue-reissue":
            command.add_argument("--row-id", required=True)
            command.add_argument("--vault-binding-id", required=True)
        if name == "background-queue-drop":
            command.add_argument("--row-id", required=True)
            command.add_argument("--reason", required=True)
        if name == "background-role-revoke":
            command.add_argument("--channel", default=None)
            command.add_argument("--host-global-root", type=Path, default=None)
        if name in {
            "background-binding-inspect",
            "background-binding-add",
            "background-binding-remove",
        }:
            command.add_argument("--vault-binding-id", required=True)
    for name in PRINCIPAL_COMMANDS:
        command = subparsers.add_parser(name)
        command.add_argument("--registry-path", type=Path, required=True)
        command.add_argument("--consumer", default=None)
        if name in {
            "principal-record-floor",
            "principal-cutover",
            "principal-verify-cutover-clean-failure",
        }:
            # Explicit mounted source paths, matching `authority-cutover`: the runtime image
            # contains no repo checkout, so nothing here may be derived from `__file__`.
            command.add_argument("--channel", required=True)
            command.add_argument("--host-global-root", type=Path, required=True)
            command.add_argument("--quiescence-proof-path", type=Path, required=True)
        if name in {"principal-record-floor", "principal-cutover"}:
            command.add_argument("--inventory-path", type=Path, required=True)
            command.add_argument("--compose-base", type=Path, required=True)
            command.add_argument("--native-producer-root", type=Path, required=True)
            # The floor preflights the posture the subsequent role write will use, so it
            # needs the same declaration `principal-bootstrap` takes.
            command.add_argument("--loopback-listener", action="store_true")
        if name in {"principal-cutover", "principal-verify-cutover-clean-failure"}:
            command.add_argument("--attempt-id", required=True)
            command.add_argument(
                "--clean-failure-receipt-path", type=Path, required=True
            )
        if name == "principal-revoke-subject":
            command.add_argument(
                "--subject",
                choices=(
                    "trusted_loopback",
                    "trusted_companion_proxy",
                    "api_key_credential",
                    "remote_mcp_grant",
                ),
                required=True,
            )
        if name == "principal-add-subject":
            command.add_argument("--subject", choices=("remote_mcp_grant",), required=True)
        if name == "principal-export-auth-state":
            command.add_argument("--credential-stdin", action="store_true")
        if name == "principal-bootstrap":
            # The credential itself is never a flag; the posture is read from server
            # configuration. This flag only declares that the deployment exposes a
            # loopback-local listener, and every request still proves loopback itself.
            command.add_argument("--loopback-listener", action="store_true")
        if name in {"principal-bootstrap", "principal-cutover"}:
            command.add_argument("--existing-install", action="store_true")
        if name == "principal-rotate-credential":
            command.add_argument("--credential-stdin", action="store_true")
        if name == "principal-add-role":
            command.add_argument("--kind", choices=("human", "agent"), required=True)
            command.add_argument("--label", required=True)
    args = parser.parse_args(argv)
    if args.command == "deployment-preflight-missing-test-instance-state-recovery":
        from app.instance.legacy_owner_recovery import (
            validate_missing_test_instance_state_recovery_host_authority,
        )

        values = vars(args).copy()
        values.pop("command")
        try:
            ledger_sha256 = validate_missing_test_instance_state_recovery_host_authority(
                **values
            )
        except (
            InstanceStatePreflightError, RegistryError, LedgerError, OSError,
            RuntimeError, ValueError, KeyError, TypeError,
        ):
            print(json.dumps({"channel": "test", "outcome": "refused"}))
            return 1
        print(json.dumps({
            "channel": "test", "outcome": "authenticated",
            "ledger_sha256": ledger_sha256,
        }, sort_keys=True))
        return 0
    if args.command == "deployment-reconstruct-missing-test-instance-state":
        from app.instance.legacy_owner_recovery import reconstruct_missing_test_instance_state

        values = vars(args).copy()
        values.pop("command")
        try:
            reconstruct_result = reconstruct_missing_test_instance_state(**values)
        except (
            InstanceStatePreflightError,
            RegistryError,
            LedgerError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
        ):
            print(json.dumps({"channel": "test", "outcome": "refused", "prepared": False}))
            return 1
        print(json.dumps(reconstruct_result, sort_keys=True))
        return 0
    if args.command in {"deployment-initialize-dormant-ownership", "deployment-bind-owner-proof", "deployment-qualify-native"}:
        from app.instance.legacy_owner_recovery import initialize_dormant_ownership, qualify_test_native_source
        values = vars(args).copy()
        values.pop("command")
        try:
            if args.command == "deployment-bind-owner-proof":
                test_result = _bind_test_owner_proof(**values)
            elif args.command == "deployment-qualify-native":
                test_result = qualify_test_native_source(**values)
            else:
                test_result = initialize_dormant_ownership(**values)
        # Expected pathlib canonicalization failures can be RuntimeError on
        # supported Python versions; the explicit TEST envelope stays redacted.
        except (InstanceStatePreflightError, RegistryError, LedgerError, OSError, RuntimeError, ValueError, KeyError, TypeError):
            print(json.dumps({"channel": "test", "outcome": "refused", "prepared": False}))
            return 1
        print(json.dumps(test_result, sort_keys=True))
        return 0
    if args.command in {
        "default-vault-get",
        "default-vault-set",
        "default-vault-clear",
    }:
        return _default_vault_command(args)
    if args.command in set(DIMENSION_COMMANDS):
        return _dimension_command(args)
    if args.command in set(PRINCIPAL_COMMANDS):
        return _principal_command(args)
    if args.command in set(BACKGROUND_COMMANDS):
        return _background_command(args)
    if args.command == "read-revision":
        return _read_revision(args.registry_path, args.consumer)
    if args.command == "mvr05-record-floor":
        from app.instance.mvr05_cutover import (
            load_mvr05_fence_plan,
            record_mvr05_runtime_floor,
            validate_mvr05_runtime_floor,
        )

        layout = InstanceStateLayout(
            root=args.registry_path.parent,
            channel_id=args.channel,
            registry_path=args.registry_path,
        )
        layout.require_existing()
        with _deployment_admission_locked(args.host_global_root):
            with _producer_transition_locked(layout):
                proof = json.loads(
                    args.quiescence_proof_path.read_text(encoding="utf-8")
                )
                _require_proved_deployment_lease(
                    host_global_root=args.host_global_root,
                    channel=args.channel,
                    nonce=proof.get("nonce"),
                )
                registry = VaultRegistryStore(args.registry_path)
                ledger = OwnershipLedger(args.host_global_root)
                # Complete any dormant legacy import while the deployment and
                # restart fences are still held.  A populated registry may
                # also need this authenticated seam when an established v1
                # ledger must be checked against the exact registered owners.
                registry_snapshot = registry.load()
                fence_plan = load_mvr05_fence_plan(args.fence_plan)
                floor_already_recorded = validate_mvr05_runtime_floor(
                    registry_snapshot,
                    fence_plan,
                )
                quiescence_proof = None
                needs_fenced_registry_consistency = registry_snapshot.revision == 0 and (
                    args.legacy_path.is_file()
                    or (ledger.path.is_file() and ledger.key_path.is_file())
                )
                if (
                    registry_snapshot.revision != 0
                    and ledger.path.is_file()
                    and ledger.key_path.is_file()
                ):
                    needs_fenced_registry_consistency = (
                        ledger.needs_fenced_registry_consistency()
                        or not floor_already_recorded
                    )
                if needs_fenced_registry_consistency:
                    quiescence_proof = _load_deployment_quiescence_proof(
                        args.quiescence_proof_path
                    )
                _prepare_legacy_registry_for_mvr05_floor(
                    channel=args.channel,
                    layout=layout,
                    registry=registry,
                    ledger=ledger,
                    legacy_path=args.legacy_path,
                    inventory_path=args.inventory_path,
                    quiescence_proof=quiescence_proof,
                    inventory_sha256=args.inventory_sha256,
                    require_populated_registry_consistency=(
                        registry_snapshot.revision != 0
                        and not floor_already_recorded
                    ),
                )
                ledger.require_existing()
                result = record_mvr05_runtime_floor(
                    registry,
                    fence=fence_plan,
                    channel_id=args.channel,
                    _capability=local_operator_storage_capability(),
                )
        print(json.dumps({"ok": True, "registry_revision": result.revision}, sort_keys=True))
        return 0
    if args.command == "settings-rebind-install-dormant":
        from app.instance.settings_rebind import _install_dormant_settings_rebind

        layout = InstanceStateLayout(
            root=args.registry_path.parent,
            channel_id=args.channel,
            registry_path=args.registry_path,
        )
        layout.require_existing()
        with _deployment_admission_locked(args.host_global_root):
            with _producer_transition_locked(layout):
                proof = json.loads(
                    args.quiescence_proof_path.read_text(encoding="utf-8")
                )
                _require_proved_deployment_lease(
                    host_global_root=args.host_global_root,
                    channel=args.channel,
                    nonce=proof.get("nonce"),
                )
                record = _install_dormant_settings_rebind(
                    VaultRegistryStore(args.registry_path),
                    _capability=local_operator_storage_capability(),  # type: ignore[arg-type]
                )
        print(
            json.dumps(
                {
                    "ok": True,
                    "desired_revision": record.desired_revision,
                    "applied_revision": record.applied_revision,
                    "phase": record.phase,
                },
                sort_keys=True,
            )
        )
        return 0
    if args.command == "settings-rebind-no-lifecycle":
        from app.instance.settings_rebind import SettingsRebindStore

        store = SettingsRebindStore(VaultRegistryStore(args.registry_path))
        record = store.read() if args.check_only else store.reconcile_no_lifecycle()
        print(
            json.dumps(
                {
                    "ok": True,
                    "desired_revision": record.desired_revision,
                    "applied_revision": record.applied_revision,
                    "phase": record.phase,
                    "reload_revision": record.reload_revision,
                    "reload_complete": (
                        record.phase == "committed"
                        and record.reload_revision == record.desired_revision
                    ),
                },
                sort_keys=True,
            )
        )
        return 0
    if args.command == "preflight":
        return _preflight_runtime(
            channel=args.channel,
            instance_state_root=args.instance_state_root,
            host_global_root=args.host_global_root,
            consumer=args.consumer,
        )
    if args.command == "scalar-rollback-preflight":
        return _preflight_scalar_rollback(
            channel=args.channel,
            registry_path=args.registry_path,
            host_global_root=args.host_global_root,
            rollback_vault_binding_id=args.rollback_vault_binding_id,
            legacy_path=args.legacy_path,
            selected_root=args.selected_root,
            compose_base=args.compose_base,
            compose_overlay=args.compose_overlay,
            gateway_config=args.gateway_config,
            native_launcher=args.native_launcher,
        )
    if args.command == "authority-cutover":
        return _activate_mvr01c_authority(
            channel=args.channel,
            instance_state_root=args.instance_state_root,
            host_global_root=args.host_global_root,
            rollback_vault_binding_id=args.rollback_vault_binding_id,
            selected_root=args.selected_root,
            compose_base=args.compose_base,
            compose_overlay=args.compose_overlay,
            gateway_config=args.gateway_config,
            native_launcher=args.native_launcher,
            inventory_path=args.inventory_path,
            quiescence_proof_path=args.quiescence_proof_path,
        )
    if args.command == "scalar-rollback-roll-forward":
        return _roll_forward_scalar_rollback(
            channel=args.channel,
            instance_state_root=args.instance_state_root,
            host_global_root=args.host_global_root,
            legacy_path=args.legacy_path,
            inventory_path=args.inventory_path,
            quiescence_proof_path=args.quiescence_proof_path,
        )
    if args.command == "deployment-begin":
        native_context = None
        native_inputs = (args.native_source_root, args.native_source_revision,
            args.native_launcher, args.expected_native_context_sha256)
        if any(value is not None for value in native_inputs):
            from app.instance.legacy_owner_recovery import capture_test_native_context, _bytes, _sha
            try:
                if not all(value is not None for value in native_inputs):
                    raise InstanceStatePreflightError("TEST native context required")
                native_context = capture_test_native_context(channel=args.channel,
                    source_root=args.native_source_root, expected_revision=args.native_source_revision,
                    instance_state_root=args.instance_state_root, host_global_root=args.host_global_root,
                    controller_pid=args.controller_pid, controller_start_token=args.controller_start_token,
                    runtime_uid=os.geteuid(), runtime_gid=os.getegid(), native_launcher=args.native_launcher)
                if _sha(_bytes(native_context)) != args.expected_native_context_sha256:
                    raise InstanceStatePreflightError("TEST native context changed")
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                print(json.dumps({"channel": "test", "outcome": "refused", "prepared": False}))
                return 1
        try:
            begun = _begin_instance_state_deployment(
                channel=args.channel, instance_state_root=args.instance_state_root,
                host_global_root=args.host_global_root, legacy_path=args.legacy_path,
                controller_pid=args.controller_pid, controller_start_token=args.controller_start_token,
                native_execution_context=native_context)
        except DeploymentAdmissionBusyError:
            # Value-free refusal: no paths, holder identity or lock details (#6733).
            print(json.dumps({"channel": args.channel, "outcome": "refused",
                "prepared": False, "reason": "deployment_admission_busy"}, sort_keys=True))
            return 1
        except (OSError, RuntimeError, ValueError):
            if native_context is None:
                raise
            print(json.dumps({"channel": "test", "outcome": "refused", "prepared": False}))
            return 1
        if native_context is not None:
            begun = {"channel": "test", "claimed": True, "activation": "inactive_fenced",
                "native_context_sha256": args.expected_native_context_sha256}
        print(json.dumps(begun, sort_keys=True))
        return 0
    if args.command == "deployment-finish":
        try:
            proof = _load_deployment_quiescence_proof(
                args.quiescence_proof_path
            )
        except InstanceStatePreflightError:
            if _deployment_lease_path(args.host_global_root).exists():
                lease = _read_deployment_lease(args.host_global_root)
            else:
                lease = _read_legacy_deployment_lease(
                    args.host_global_root
                )
            if (
                lease.get("phase") != "cleanup"
                or lease.get("channel_id") != args.channel
                or (
                    lease.get("schema")
                    not in {
                        _DEPLOYMENT_LEASE_SCHEMA,
                        _DEPLOYMENT_COMPATIBILITY_BLOCK_SCHEMA,
                    }
                )
            ):
                raise
            proof = None
        print(
            json.dumps(
                _finish_instance_state_deployment(
                    channel=args.channel,
                    instance_state_root=args.instance_state_root,
                    host_global_root=args.host_global_root,
                    legacy_path=args.legacy_path,
                    inventory_path=args.inventory_path,
                    backup_root=args.backup_root,
                    restore_root=args.restore_root,
                    quiescence_proof=proof,
                ),
                sort_keys=True,
            )
        )
        return 0
    if args.command == "deployment-release":
        from app.instance.legacy_owner_recovery import native_operation_refusal
        with native_operation_refusal(args.host_global_root):
            release_result = _release_instance_state_deployment_lease(
                channel=args.channel,
                host_global_root=args.host_global_root,
                controller_pid=args.controller_pid,
                controller_start_token=args.controller_start_token,
            )
        print(
            json.dumps(
                release_result,
                sort_keys=True,
            )
        )
        return 0
    if args.command == "deployment-recover-lost-lease":
        print(json.dumps(_recover_lost_ownership_lease(
            channel=args.channel,
            instance_state_root=args.instance_state_root,
            host_global_root=args.host_global_root,
            backup_root=args.backup_root,
            quiescence_proof_path=args.quiescence_proof_path,
            owner_receipt_path=args.owner_receipt_path,
            vault_binding_id=args.vault_binding_id,
        ), sort_keys=True))
        return 0
    if args.command == "deployment-reattest-legacy-owner":
        from app.instance.legacy_owner_recovery import reattest_legacy_owner

        try:
            receipt = reattest_legacy_owner(**{
                name: value for name, value in vars(args).items() if name != "command"
            })
        except (OSError, ValueError, KeyError, TypeError, LedgerError, RegistryError, InstanceStatePreflightError):
            print(json.dumps({"ok": False, "error": "DEV owner re-attestation refused"}))
            return 1
        print(json.dumps(receipt, sort_keys=True))
        return 0
    if args.command == "deployment-prove":
        from app.instance.legacy_owner_recovery import native_operation_refusal
        with native_operation_refusal(args.host_global_root):
            proof = _prove_instance_state_quiescence(
                channel=args.channel, host_global_root=args.host_global_root, inventory_path=args.inventory_path
            )
        if proof.native_execution_context is not None:
            print(json.dumps({"channel": "test", "proved": True, "activation": "inactive_fenced",
                "inventory_digest": proof.inventory_digest}, sort_keys=True))
            return 0
        print(
            json.dumps(
                {
                    "channel_id": proof.channel_id,
                    "nonce": proof.nonce,
                    "inventory_digest": proof.inventory_digest,
                    "lease_path": str(proof.lease_path),
                    "controller": {
                        "pid": proof.controller_pid,
                        "start_token": proof.controller_start_token,
                    },
                },
                sort_keys=True,
            )
        )
        return 0
    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "InstanceRegistryRuntime",
]
