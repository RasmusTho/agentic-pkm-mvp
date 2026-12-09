from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from app.events.models import new_event
from app.instance import mvr05_cutover as mvr05_cutover_module
from app.instance import ownership_ledger as ownership_ledger_module
from app.instance import runtime as runtime_module
from app.instance.instance_state import InstanceStateLayout
from app.instance.filesystem_identity import resolve_filesystem_root_identity
from app.instance.local_operator_principal import (
    LocalOperatorPrincipalStore,
    PROVENANCE_FRESH_BOOTSTRAP,
    SUBJECT_LOOPBACK,
)
from app.instance.mvr05_cutover import (
    Mvr05CutoverError,
    discover_db_producer_fence,
)
from app.instance.ownership_ledger import (
    LegacyOwner,
    LedgerError,
    LedgerKeyError,
    OwnershipLedger,
)
from app.instance.vault_registry import (
    AppLocalSettingsStore,
    KnownVaultRef,
    RemovalTombstone,
    VaultRegistration,
    VaultRegistryStore,
)
from app.services import outbox
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY
from tests.helpers.mvr01c_authority import establish_authority_window, finish_authority_window


REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.not_pg


def _active_runtime(tmp_path: Path, monkeypatch) -> tuple[VaultRegistryStore, Path]:
    root = tmp_path / "vault"
    root.mkdir()
    registry = VaultRegistryStore(tmp_path / "instance" / "vault-registry.md")
    registered = registry.register(
        VaultRegistration("binding-a", f"path:{root}", str(root)),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    extensions = dict(registered.extensions)
    extensions["scalarRollback"] = {
        "schema": "agentic-pkm.scalar-rollback-floor.v1",
        "targetVaultBindingId": "binding-a",
        "targetRef": f"path:{root}",
        "targetPath": str(root),
        "forkRegistryRevision": registered.revision,
        "gatewayPreflight": "authenticated-mutation-filter",
        "nativeGuardPreflight": "deny-by-default",
        "rollForwardLineage": "agentic-pkm.scalar-roll-forward-lineage.v1",
        "composePolicySha256": "a" * 64,
        "gatewayPolicySha256": "b" * 64,
        "nativeLauncherSha256": "c" * 64,
    }
    with registry._locked():
        registry._write_locked(
            replace(registered, authority="active", extensions=extensions)
        )
    LocalOperatorPrincipalStore(
        registry.path.parent / "local-operator-principal.json"
    ).bootstrap(
        credential=None,
        subjects=(SUBJECT_LOOPBACK,),
        migration_provenance=PROVENANCE_FRESH_BOOTSTRAP,
        floor_guard=lambda: True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger = OwnershipLedger(tmp_path / "host-global")
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-a",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-a", _capability=STORAGE_MUTATION_CAPABILITY)
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(registry.path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(ledger.root))
    monkeypatch.setenv("VAULT_ROOT", str(root))
    monkeypatch.setenv("PKM_ENVIRONMENT", "dev")
    return registry, root


def test_all_old_scalar_db_clients_are_stopped_before_binding_keyed_migration() -> None:
    plan = discover_db_producer_fence(REPO_ROOT / "docker-compose.yaml")
    deployment = (REPO_ROOT / "scripts/lib/instance_state_deployment.sh").read_text()
    floor_marker = "python -m app.instance.runtime mvr05-record-floor"
    migration = (REPO_ROOT / "scripts/deploy_channel.sh").read_text()

    assert plan.migration_runner == "migrate"
    assert set(plan.stopped_services) == {
        "api",
        "worker",
        "watcher",
        "heimdal-capture-watch",
    }
    assert 'compose-fence-plan' in deployment
    assert 'stop "${mvr05_stop_service_args[@]}"' in deployment
    assert 'DEPLOY_COMPOSE_FENCE_CONFIG_OUTPUT="${mvr05_effective_compose_path}"' in deployment
    assert "redact-compose-fence-config" in (
        REPO_ROOT / "scripts/lib/deploy_channel_compose.sh"
    ).read_text()
    assert deployment.index(floor_marker) < deployment.rindex("deployment-finish")
    assert migration.rindex("prepare_instance_state_deployment") < migration.rindex(
        "apply_changed_migrations"
    )
    assert "target_sha}:app/instance/mvr05_cutover.py" in migration
    assert "target_sha}:app/instance/runtime.py" not in migration


def _floor_command(tmp_path, monkeypatch) -> tuple[list[str], Path, Path]:
    registry_path = tmp_path / "instance-state" / "agentic-pkm" / "vault-registry.md"
    host_global_root = tmp_path / "host-global"
    registry_path.parent.mkdir(parents=True, mode=0o700)
    host_global_root.mkdir(mode=0o700)
    proof_path = tmp_path / "quiescence-proof.json"
    proof_path.write_text(json.dumps({"nonce": "fresh-deployment"}), encoding="utf-8")
    fence_path = tmp_path / "mvr05-fence-plan.json"
    fence_path.write_text(
        json.dumps(discover_db_producer_fence(REPO_ROOT / "docker-compose.yaml").as_payload()),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        runtime_module,
        "_require_proved_deployment_lease",
        lambda **_kwargs: None,
    )
    return (
        [
            "mvr05-record-floor",
            "--channel",
            "dev",
            "--registry-path",
            str(registry_path),
            "--host-global-root",
            str(host_global_root),
            "--legacy-path",
            str(tmp_path / "app-local.md"),
            "--inventory-path",
            str(host_global_root / "legacy-owner-inventory.json"),
            "--inventory-sha256",
            "0" * 64,
            "--quiescence-proof-path",
            str(proof_path),
            "--fence-plan",
            str(fence_path),
        ],
        registry_path,
        host_global_root,
    )


def _legacy_owner_inventory(
    owners: list[dict[str, str]],
    *,
    retired_owner_identities: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    identities = []
    for owner in owners:
        resolved_root = Path(owner["root"]).resolve(strict=False)
        identity = resolve_filesystem_root_identity(owner["root"])
        identities.append(
            {
                "channel_id": owner["channel_id"],
                "root": owner["root"],
                "identity": (
                    f"inode:{identity.device}:{identity.inode}"
                    if identity.materialized
                    else f"path:{identity.canonical_path}"
                ),
                "ancestor_identities": sorted(
                    f"path:{identity.canonical_path}"
                    for ancestor in Path(owner["root"]).resolve().parents
                    for identity in (resolve_filesystem_root_identity(ancestor),)
                ),
                "legacy_ancestor_identities": [
                    f"inode:{identity.device}:{identity.inode}"
                    for ancestor in resolved_root.parents
                    for identity in (resolve_filesystem_root_identity(ancestor),)
                ],
            }
        )
    source_evidence = {
        "docker": [],
        "config": [],
        "owners": owners,
        "owner_identities": identities,
        "retired_owner_identities": retired_owner_identities or [],
    }
    return {
        "schema": "agentic-pkm.legacy-owner-inventory.v1",
        "inventory_complete": True,
        "writers_drained": True,
        "source_probe_count": 2,
        "validated_after_quiescence": True,
        "source_digest": hashlib.sha256(
            json.dumps(source_evidence, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "source_evidence": source_evidence,
        "owners": owners,
    }


def _rewrite_inventory_file_for_test(command: list[str], payload: dict[str, object]) -> None:
    inventory_path = Path(command[command.index("--inventory-path") + 1])
    source_evidence = payload["source_evidence"]
    assert isinstance(source_evidence, dict)
    payload["source_digest"] = hashlib.sha256(
        json.dumps(source_evidence, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    encoded = json.dumps(payload).encode()
    inventory_path.write_bytes(encoded)
    inventory_path.chmod(0o600)
    command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
        encoded
    ).hexdigest()


def _populated_legacy_floor_case(
    tmp_path: Path,
    *,
    inventory_binding_id: str = "binding-existing",
    include_tombstone: bool = False,
) -> tuple[list[str], Path, OwnershipLedger, Path, str]:
    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    test_root = tmp_path / "existing-test-vault"
    prod_root = tmp_path / "existing-prod-vault"
    test_root.mkdir()
    prod_root.mkdir()
    retired_root = tmp_path / "retired-test-vault"
    if include_tombstone:
        retired_root.mkdir()

    ledger = OwnershipLedger(ownership_root)
    for channel, binding_id, root in (
        ("test", "binding-existing", test_root),
        ("prod", "binding-foreign", prod_root),
    ):
        ledger.reserve(
            channel_id=channel,
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    if include_tombstone:
        ledger.reserve(
            channel_id="test",
            vault_binding_id="binding-retired",
            root=retired_root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate("binding-retired", _capability=STORAGE_MUTATION_CAPABILITY)
        ledger.release_to_tombstone(
            "binding-retired", _capability=STORAGE_MUTATION_CAPABILITY
        )
    legacy_roots = (test_root, prod_root, *((retired_root,) if include_tombstone else ()))
    _rewrite_ledger_as_authenticated_v1(ledger, *legacy_roots)

    registry_path = state_root / "agentic-pkm" / "vault-registry.md"
    registry = VaultRegistryStore(registry_path)
    initial = registry.load()
    registered = registry.register(
        VaultRegistration(
            "binding-existing",
            f"path:{test_root}",
            str(test_root),
        ),
        expected_revision=initial.revision,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    if include_tombstone:
        registered = registry.register(
            VaultRegistration(
                "binding-retired",
                f"path:{retired_root}",
                str(retired_root),
            ),
            expected_revision=registered.revision,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        registry.commit_state(
            registrations={
                binding_id: registration
                for binding_id, registration in registered.registrations.items()
                if binding_id != "binding-retired"
            },
            removal_tombstones={
                "binding-retired": RemovalTombstone(
                    vault_binding_id="binding-retired",
                    ref=f"path:{retired_root}",
                    path=str(retired_root),
                    vault_id=None,
                    local_instance_id=None,
                    content_epoch=1,
                )
            },
            expected_revision=registered.revision,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )

    retired_owner_identities: list[dict[str, object]] = []
    if include_tombstone:
        for channel_id, binding_id, root in ledger.retired_owner_roots(
            allow_legacy=True
        ):
            root_identity = resolve_filesystem_root_identity(root)
            retired_owner_identities.append(
                {
                    "channel_id": channel_id,
                    "vault_binding_id": binding_id,
                    "root": str(root),
                    "identity": f"inode:{root_identity.device}:{root_identity.inode}",
                    "ancestor_identities": sorted(
                        f"path:{ancestor}"
                        for ancestor in root.parents
                    ),
                    "legacy_ancestor_identities": [
                        f"inode:{identity.device}:{identity.inode}"
                        for ancestor in root.parents
                        for identity in (resolve_filesystem_root_identity(ancestor),)
                    ],
                }
            )

    legacy_path = tmp_path / "absent-app-local.md"
    controller_start_token = "linux:" + "0" * 64
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    empty_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [empty_digest, empty_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )

    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {
                        "channel_id": "test",
                        "vault_binding_id": inventory_binding_id,
                        "root": str(test_root),
                    },
                    {
                        "channel_id": "prod",
                        "vault_binding_id": "binding-foreign",
                        "root": str(prod_root),
                    },
                ],
                retired_owner_identities=retired_owner_identities,
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    # The deployment container is mount-blind; host identity evidence stays in
    # the digest-bound owner inventory while the roots are absent.
    test_root.rmdir()
    prod_root.rmdir()
    if include_tombstone:
        retired_root.rmdir()

    fence_plan = tmp_path / "mvr05-fence-plan.json"
    fence_plan.write_text(
        json.dumps(
            discover_db_producer_fence(REPO_ROOT / "docker-compose.yaml").as_payload()
        ),
        encoding="utf-8",
    )
    proof_path = ownership_root / "deployment-quiescence-proof.json"
    command = [
        "mvr05-record-floor",
        "--channel",
        "test",
        "--registry-path",
        str(registry_path),
        "--host-global-root",
        str(ownership_root),
        "--legacy-path",
        str(legacy_path),
        "--inventory-path",
        str(owner_inventory),
        "--inventory-sha256",
        hashlib.sha256(owner_inventory.read_bytes()).hexdigest(),
        "--quiescence-proof-path",
        str(proof_path),
        "--fence-plan",
        str(fence_plan),
    ]
    return (
        command,
        registry_path,
        ledger,
        legacy_path,
        controller_start_token,
    )


def _interrupt_populated_floor_after_v2_write(
    command: list[str],
    ledger: OwnershipLedger,
    monkeypatch,
) -> None:
    def stop_before_floor(*_args, **_kwargs):
        raise RuntimeError("injected stop before floor recording")

    with monkeypatch.context() as patcher:
        patcher.setattr(
            mvr05_cutover_module,
            "record_mvr05_runtime_floor",
            stop_before_floor,
        )
        with pytest.raises(RuntimeError, match="stop before floor recording"):
            runtime_module.main(command)

    assert ledger.require_existing().schema == ownership_ledger_module.LEDGER_SCHEMA
    assert not ledger.rotation_path.exists()


def _prepare_fresh_v2_retry_without_retired_rows(
    command: list[str],
    *,
    registry_path: Path,
    ledger: OwnershipLedger,
    legacy_path: Path,
    controller_start_token: str,
) -> Path:
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=registry_path.parent.parent,
        host_global_root=ledger.root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    proof_path = Path(command[command.index("--quiescence-proof-path") + 1])
    assert runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ledger.root,
        inventory_path=ledger.root / "deployment-quiescence-inventory.json",
    )

    inventory_path = Path(command[command.index("--inventory-path") + 1])
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    source_evidence = inventory["source_evidence"]
    assert isinstance(source_evidence, dict)
    source_evidence["retired_owner_identities"] = []
    # Model the current v2 host producer: it emits live-owner evidence but no
    # retired-owner roots. The runtime binds this fresh receipt to the new proof.
    for field in (
        "deployment_nonce",
        "controller",
        "quiescence_inventory_digest",
        "receipt_digest",
    ):
        inventory.pop(field, None)
    _rewrite_inventory_file_for_test(command, inventory)
    command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
        inventory_path.read_bytes()
    ).hexdigest()
    assert proof_path.exists()
    return inventory_path


def test_populated_mvr05_registry_converges_matching_legacy_ledger_before_floor(
    tmp_path,
) -> None:
    (
        command,
        registry_path,
        ledger,
        legacy_path,
        controller_start_token,
    ) = _populated_legacy_floor_case(tmp_path)

    assert runtime_module.main(command) == 0

    migrated = ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete
    assert set(migrated.leases) == {"binding-existing", "binding-foreign"}
    registry = VaultRegistryStore(registry_path).load()
    assert registry.authority == "dormant"
    assert registry.revision == 2
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert set(registry.registrations) == {"binding-existing"}
    assert not legacy_path.exists()

    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_mount_blind_v1_complete_converged_path_chain_migrates(tmp_path) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path)
    )
    _set_v1_path_ancestor_fingerprints(
        ledger,
        "binding-existing",
        tmp_path / "existing-test-vault",
    )

    assert runtime_module.main(command) == 0

    migrated = ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete
    assert set(migrated.leases) == {"binding-existing", "binding-foreign"}
    registry = VaultRegistryStore(registry_path).load()
    assert registry.authority == "dormant"
    assert registry.revision == 2
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert set(registry.registrations) == {"binding-existing"}

    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


@pytest.mark.parametrize("chain_shape", ["partial", "altered"])
def test_mount_blind_v1_partial_or_mismatched_path_chain_fails_closed(
    tmp_path,
    chain_shape: str,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path)
    )
    _set_v1_path_ancestor_fingerprints(
        ledger,
        "binding-existing",
        tmp_path / "existing-test-vault",
        omit_one=chain_shape == "partial",
        alter_one=chain_shape == "altered",
    )
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="owner fields are not registry-authenticated",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert "minimumRuntimeSchema" not in VaultRegistryStore(registry_path).load().extensions.get(
        "runtimeFloors", {}
    )
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_registry_converges_authenticated_legacy_tombstone(
    tmp_path,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )

    assert runtime_module.main(command) == 0

    migrated = ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert set(migrated.tombstones) == {"binding-retired"}
    assert migrated.tombstones["binding-retired"].channel_id == "test"
    registry = VaultRegistryStore(registry_path).load()
    assert registry.authority == "dormant"
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert set(registry.removal_tombstones) == {"binding-retired"}
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_registry_rejects_mismatched_legacy_tombstone_path(
    tmp_path,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    registry_store = VaultRegistryStore(registry_path)
    registry = registry_store.load()
    tombstone = registry.removal_tombstones["binding-retired"]
    registry_store.commit_state(
        registrations=dict(registry.registrations),
        removal_tombstones={
            "binding-retired": replace(
                tombstone,
                ref="path:/different-retired-root",
                path="/different-retired-root",
            )
        },
        expected_revision=registry.revision,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="tombstones do not match the registered channel",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert "minimumRuntimeSchema" not in VaultRegistryStore(registry_path).load().extensions.get(
        "runtimeFloors", {}
    )
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


@pytest.mark.parametrize(
    ("evidence_change", "expected_error"),
    [
        ("missing", "tombstones do not match the registered channel"),
        ("tampered", "tombstone fields are not registry-authenticated"),
    ],
)
def test_populated_mvr05_registry_rejects_missing_or_tampered_retired_evidence(
    tmp_path,
    evidence_change: str,
    expected_error: str,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    inventory_path = Path(command[command.index("--inventory-path") + 1])
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    source_evidence = inventory["source_evidence"]
    assert isinstance(source_evidence, dict)
    retired_rows = source_evidence["retired_owner_identities"]
    assert isinstance(retired_rows, list) and len(retired_rows) == 1
    if evidence_change == "missing":
        source_evidence["retired_owner_identities"] = []
    else:
        row = retired_rows[0]
        assert isinstance(row, dict)
        row["identity"] = "inode:0:0"
    _rewrite_inventory_file_for_test(command, inventory)
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(runtime_module.InstanceStatePreflightError, match=expected_error):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert "minimumRuntimeSchema" not in VaultRegistryStore(registry_path).load().extensions.get(
        "runtimeFloors", {}
    )
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_registry_rejects_legacy_binding_mismatch_before_floor(
    tmp_path,
) -> None:
    (
        command,
        registry_path,
        ledger,
        _legacy_path,
        controller_start_token,
    ) = _populated_legacy_floor_case(
        tmp_path,
        inventory_binding_id="binding-mismatch",
    )
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="does not match the registered root",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    floors = VaultRegistryStore(registry_path).load().extensions.get("runtimeFloors", {})
    assert "minimumRuntimeSchema" not in floors
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_registry_rejects_invalid_fence_before_legacy_migration(
    tmp_path,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path)
    )
    fence_path = Path(command[command.index("--fence-plan") + 1])
    invalid_fence = json.loads(fence_path.read_text(encoding="utf-8"))
    invalid_fence["stopped_services"].append(invalid_fence["migration_runner"])
    fence_path.write_text(json.dumps(invalid_fence), encoding="utf-8")
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        mvr05_cutover_module.Mvr05CutoverError,
        match="fence plan receipt is invalid",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_retry_recovers_v1_after_rotation_journal_cleanup(
    tmp_path,
    monkeypatch,
) -> None:
    command, registry_path, ledger, _legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path)
    )
    legacy_bytes = ledger.path.read_bytes()
    ledger.rotation_path.write_text(
        json.dumps(
            {
                "schema": ownership_ledger_module.ROTATION_SCHEMA,
                "key": json.loads(ledger.key_path.read_text(encoding="utf-8")),
                "ledger": json.loads(legacy_bytes),
            }
        ),
        encoding="utf-8",
    )
    ledger.rotation_path.chmod(0o600)
    original_write = OwnershipLedger._write_ledger_locked

    def interrupt_v2_write(self, candidate, key):
        if candidate.schema == ownership_ledger_module.LEDGER_SCHEMA:
            raise OSError("injected interruption after legacy journal cleanup")
        original_write(self, candidate, key)

    with monkeypatch.context() as patcher:
        patcher.setattr(OwnershipLedger, "_write_ledger_locked", interrupt_v2_write)
        with pytest.raises(OSError, match="after legacy journal cleanup"):
            runtime_module.main(command)

    assert ledger.path.read_bytes() == legacy_bytes
    assert not ledger.rotation_path.exists()
    registry = VaultRegistryStore(registry_path).load()
    assert "minimumRuntimeSchema" not in registry.extensions.get("runtimeFloors", {})

    inventory_path = Path(command[command.index("--inventory-path") + 1])
    command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
        inventory_path.read_bytes()
    ).hexdigest()
    assert runtime_module.main(command) == 0

    migrated = ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    registry = VaultRegistryStore(registry_path).load()
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert registry.authority == "dormant"
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_retry_recovers_committed_v2_with_legacy_rotation_journal(
    tmp_path,
    monkeypatch,
) -> None:
    command, registry_path, ledger, legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    inventory_path = Path(command[command.index("--inventory-path") + 1])
    unbound_inventory_bytes = inventory_path.read_bytes()
    proof_path = Path(command[command.index("--quiescence-proof-path") + 1])
    first_proof = json.loads(proof_path.read_text(encoding="utf-8"))
    interrupted_journal = {
        "schema": ownership_ledger_module.ROTATION_SCHEMA,
        "key": json.loads(ledger.key_path.read_text(encoding="utf-8")),
        "ledger": json.loads(ledger.path.read_text(encoding="utf-8")),
    }

    def stop_after_ledger_convergence(*_args, **_kwargs):
        raise RuntimeError("injected stop before floor recording")

    with monkeypatch.context() as patcher:
        patcher.setattr(
            mvr05_cutover_module,
            "record_mvr05_runtime_floor",
            stop_after_ledger_convergence,
        )
        with pytest.raises(RuntimeError, match="stop before floor recording"):
            runtime_module.main(command)

    migrated = ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    registry = VaultRegistryStore(registry_path).load()
    assert "minimumRuntimeSchema" not in registry.extensions.get("runtimeFloors", {})

    # Recreate the v2 + matching-v1-journal state left by the previous release's
    # write-then-unlink ordering, then verify the production retry repairs it.
    ledger.rotation_path.write_text(json.dumps(interrupted_journal), encoding="utf-8")
    ledger.rotation_path.chmod(0o600)
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()
    journal_before = ledger.rotation_path.read_bytes()
    with pytest.raises(
        LedgerError,
        match="legacy ownership ledger requires fenced registry authority",
    ):
        ledger.require_existing()
    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert ledger.rotation_path.read_bytes() == journal_before

    command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
        inventory_path.read_bytes()
    ).hexdigest()

    mismatched_journal = json.loads(json.dumps(interrupted_journal))
    mismatched_journal["ledger"]["leases"]["binding-existing"]["channel_id"] = "prod"
    ledger.rotation_path.write_text(json.dumps(mismatched_journal), encoding="utf-8")
    mismatched_journal_bytes = ledger.rotation_path.read_bytes()
    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="owner fields are not registry-authenticated",
    ):
        runtime_module.main(command)
    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert ledger.rotation_path.read_bytes() == mismatched_journal_bytes

    tampered_ancestors = json.loads(json.dumps(interrupted_journal))
    original_ancestors = tampered_ancestors["ledger"]["leases"][
        "binding-existing"
    ]["ancestor_fingerprints"]
    tampered_ancestors["ledger"]["leases"]["binding-existing"][
        "ancestor_fingerprints"
    ] = ["a" * 64 for _ in original_ancestors]
    ledger.rotation_path.write_text(json.dumps(tampered_ancestors), encoding="utf-8")
    tampered_ancestor_bytes = ledger.rotation_path.read_bytes()
    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="owner fields are not registry-authenticated",
    ):
        runtime_module.main(command)
    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert ledger.rotation_path.read_bytes() == tampered_ancestor_bytes

    ledger.rotation_path.write_bytes(journal_before)
    ledger.rotation_path.chmod(0o600)

    # A deployment producer releases an interrupted attempt and issues a fresh
    # proof and owner receipt. Recovery must compare the migrated snapshot after
    # applying this retry's receipt digest, not against the previous attempt's
    # stored digest.
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True

    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=registry_path.parent.parent,
        host_global_root=ledger.root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ledger.root,
        inventory_path=ledger.root / "deployment-quiescence-inventory.json",
    )
    second_proof = json.loads(proof_path.read_text(encoding="utf-8"))
    assert second_proof["nonce"] != first_proof["nonce"]
    inventory_path.write_bytes(unbound_inventory_bytes)
    inventory_path.chmod(0o600)
    command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
        unbound_inventory_bytes
    ).hexdigest()
    assert runtime_module.main(command) == 0

    assert not ledger.rotation_path.exists()
    migrated = ledger.require_existing()
    refreshed_inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    assert migrated.leases["binding-existing"].owner_receipt_digest == refreshed_inventory[
        "receipt_digest"
    ]
    assert migrated.tombstones["binding-retired"].channel_id == "test"
    registry = VaultRegistryStore(registry_path).load()
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert registry.authority == "dormant"
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_populated_mvr05_retry_recovers_committed_v2_without_journal_or_retired_rows(
    tmp_path,
    monkeypatch,
) -> None:
    command, registry_path, ledger, legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    _interrupt_populated_floor_after_v2_write(command, ledger, monkeypatch)
    registry = VaultRegistryStore(registry_path).load()
    assert "minimumRuntimeSchema" not in registry.extensions.get("runtimeFloors", {})

    inventory_path = _prepare_fresh_v2_retry_without_retired_rows(
        command,
        registry_path=registry_path,
        ledger=ledger,
        legacy_path=legacy_path,
        controller_start_token=controller_start_token,
    )
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    assert inventory["source_evidence"]["retired_owner_identities"] == []

    assert runtime_module.main(command) == 0

    migrated = ledger.require_existing()
    refreshed_inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.leases["binding-existing"].owner_receipt_digest == refreshed_inventory[
        "receipt_digest"
    ]
    assert migrated.tombstones["binding-retired"].channel_id == "test"
    assert not ledger.rotation_path.exists()
    registry = VaultRegistryStore(registry_path).load()
    assert registry.extensions["runtimeFloors"]["minimumRuntimeSchema"] == "mvr-05"
    assert registry.authority == "dormant"
    ledger_after_floor = ledger.path.read_bytes()
    registry_after_floor = registry_path.read_bytes()
    assert runtime_module.main(command) == 0
    assert ledger.path.read_bytes() == ledger_after_floor
    assert registry_path.read_bytes() == registry_after_floor
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


@pytest.mark.parametrize("inventory_failure", ["missing", "invalid"])
def test_populated_mvr05_v2_retry_requires_fresh_owner_inventory(
    tmp_path,
    monkeypatch,
    inventory_failure: str,
) -> None:
    command, registry_path, ledger, legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    _interrupt_populated_floor_after_v2_write(command, ledger, monkeypatch)
    inventory_path = _prepare_fresh_v2_retry_without_retired_rows(
        command,
        registry_path=registry_path,
        ledger=ledger,
        legacy_path=legacy_path,
        controller_start_token=controller_start_token,
    )
    if inventory_failure == "missing":
        inventory_path.unlink()
    else:
        inventory_path.write_text("{}", encoding="utf-8")
        inventory_path.chmod(0o600)
        command[command.index("--inventory-sha256") + 1] = hashlib.sha256(
            inventory_path.read_bytes()
        ).hexdigest()
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="complete drained legacy-owner inventory is required",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert "minimumRuntimeSchema" not in VaultRegistryStore(registry_path).load().extensions.get(
        "runtimeFloors", {}
    )
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


@pytest.mark.parametrize("tamper", ["stored_ancestors", "registry_tombstone_path"])
def test_populated_mvr05_v2_retry_rejects_tampered_retired_identity(
    tmp_path,
    monkeypatch,
    tamper: str,
) -> None:
    command, registry_path, ledger, legacy_path, controller_start_token = (
        _populated_legacy_floor_case(tmp_path, include_tombstone=True)
    )
    _interrupt_populated_floor_after_v2_write(command, ledger, monkeypatch)
    _prepare_fresh_v2_retry_without_retired_rows(
        command,
        registry_path=registry_path,
        ledger=ledger,
        legacy_path=legacy_path,
        controller_start_token=controller_start_token,
    )
    if tamper == "stored_ancestors":
        payload = json.loads(ledger.path.read_text(encoding="utf-8"))
        ancestors = payload["tombstones"]["binding-retired"][
            "ancestor_fingerprints"
        ]
        ancestors[0] = "a" * 64
        ledger.path.write_text(json.dumps(payload), encoding="utf-8")
        ledger.path.chmod(0o600)
    else:
        registry_store = VaultRegistryStore(registry_path)
        registry = registry_store.load()
        tombstone = registry.removal_tombstones["binding-retired"]
        registry_store.commit_state(
            registrations=dict(registry.registrations),
            removal_tombstones={
                "binding-retired": replace(
                    tombstone,
                    ref="path:/different-retired-root",
                    path="/different-retired-root",
                )
            },
            expected_revision=registry.revision,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
    ledger_before = ledger.path.read_bytes()
    key_before = ledger.key_path.read_bytes()
    registry_before = registry_path.read_bytes()

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="registry/ledger consistency verification failed",
    ):
        runtime_module.main(command)

    assert ledger.path.read_bytes() == ledger_before
    assert ledger.key_path.read_bytes() == key_before
    assert registry_path.read_bytes() == registry_before
    assert "minimumRuntimeSchema" not in VaultRegistryStore(registry_path).load().extensions.get(
        "runtimeFloors", {}
    )
    release = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ledger.root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_mvr05_floor_waits_for_digest_matched_owner_inventory(
    tmp_path, monkeypatch
) -> None:
    """A stale bind-mount view may not stand in for the deployed receipt."""

    inventory = tmp_path / "legacy-owner-inventory.json"
    payload = _legacy_owner_inventory([])
    inventory.write_text(json.dumps(payload), encoding="utf-8")
    inventory.chmod(0o600)
    expected_sha256 = hashlib.sha256(inventory.read_bytes()).hexdigest()
    original_read_bytes = Path.read_bytes
    reads = 0

    def stale_read(self: Path) -> bytes:
        nonlocal reads
        if self == inventory:
            reads += 1
            if reads == 1:
                return b'{"stale":'
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", stale_read)
    monkeypatch.setattr(runtime_module.time, "sleep", lambda _seconds: None)

    received = runtime_module._load_legacy_owner_inventory_payload(
        inventory,
        expected_sha256=expected_sha256,
    )

    assert received == payload
    assert reads == 2


def test_mvr05_floor_rejects_unmatched_or_malformed_owner_inventory(
    tmp_path, monkeypatch
) -> None:
    """The digest barrier must not turn either stale or malformed data into success."""

    inventory = tmp_path / "legacy-owner-inventory.json"
    inventory.write_text('{"stale":true}', encoding="utf-8")
    inventory.chmod(0o600)
    original_monotonic = runtime_module.time.monotonic
    times = iter((0.0, 2.0))
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(runtime_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="did not converge to the expected deployed digest",
    ):
        runtime_module._load_legacy_owner_inventory_payload(
            inventory,
            expected_sha256="0" * 64,
        )

    monkeypatch.setattr(runtime_module.time, "monotonic", original_monotonic)
    malformed = b'{"incomplete":'
    inventory.write_bytes(malformed)
    inventory.chmod(0o600)

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="complete drained legacy-owner inventory is required",
    ):
        runtime_module._load_legacy_owner_inventory_payload(
            inventory,
            expected_sha256=hashlib.sha256(malformed).hexdigest(),
        )


def test_floor_producer_seeds_protected_ledger_before_first_registry_write(
    tmp_path, monkeypatch
) -> None:
    """A fresh host must not look like an established registry with lost authority."""

    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    record_floor = mvr05_cutover_module.record_mvr05_runtime_floor

    def record_floor_after_ledger(*args, **kwargs):
        OwnershipLedger(host_global_root).require_existing()
        return record_floor(*args, **kwargs)

    monkeypatch.setattr(
        mvr05_cutover_module,
        "record_mvr05_runtime_floor",
        record_floor_after_ledger,
    )

    assert runtime_module.main(command) == 0

    ledger = OwnershipLedger(host_global_root).require_existing()
    assert ledger.legacy_bootstrap_complete is False
    assert VaultRegistryStore(registry_path).load().revision == 1


def test_floor_producer_holds_stopped_window_through_floor_commit(
    tmp_path, monkeypatch
) -> None:
    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    record_started = threading.Event()
    admission_acquired = threading.Event()
    producer_acquired = threading.Event()
    record_floor = mvr05_cutover_module.record_mvr05_runtime_floor
    layout = runtime_module.InstanceStateLayout(
        root=registry_path.parent,
        channel_id="dev",
        registry_path=registry_path,
    )

    def competing_release() -> None:
        assert record_started.wait(timeout=1)
        with runtime_module._deployment_admission_locked(host_global_root):
            admission_acquired.set()

    def competing_producer() -> None:
        assert record_started.wait(timeout=1)
        with runtime_module._producer_transition_locked(layout):
            producer_acquired.set()

    def record_while_stopped(*args, **kwargs):
        record_started.set()
        assert not admission_acquired.wait(timeout=0.1)
        assert not producer_acquired.wait(timeout=0.1)
        return record_floor(*args, **kwargs)

    monkeypatch.setattr(
        mvr05_cutover_module,
        "record_mvr05_runtime_floor",
        record_while_stopped,
    )
    competitor = threading.Thread(target=competing_release)
    producer = threading.Thread(target=competing_producer)
    competitor.start()
    producer.start()

    assert runtime_module.main(command) == 0
    competitor.join(timeout=1)
    producer.join(timeout=1)

    assert not competitor.is_alive()
    assert not producer.is_alive()
    assert admission_acquired.is_set()
    assert producer_acquired.is_set()


def test_floor_producer_preserves_established_ledger_identity(tmp_path, monkeypatch) -> None:
    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    assert runtime_module.main(command) == 0
    before = OwnershipLedger(host_global_root).require_existing()

    assert runtime_module.main(command) == 0

    after = OwnershipLedger(host_global_root).require_existing()
    assert (after.key_id, after.generation) == (before.key_id, before.generation)
    assert VaultRegistryStore(registry_path).load().revision == 1


def test_established_legacy_ledger_converges_before_mvr05_floor(tmp_path) -> None:
    """A dormant registry must not strand an authenticated v1 host ledger."""

    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    foreign_root = tmp_path / "foreign-vault"
    foreign_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.reserve(
        channel_id="prod",
        vault_binding_id="binding-foreign",
        root=foreign_root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-foreign", _capability=STORAGE_MUTATION_CAPABILITY)
    _rewrite_ledger_as_authenticated_v1(ledger, root, foreign_root)
    registry = VaultRegistryStore(tmp_path / "instance" / "vault-registry.md").load()

    def host_owner(channel: str, owner_root: Path) -> LegacyOwner:
        root_identity = resolve_filesystem_root_identity(owner_root)
        ancestor_identities = tuple(
            f"inode:{identity.device}:{identity.inode}"
            for ancestor in owner_root.resolve().parents
            for identity in (resolve_filesystem_root_identity(ancestor),)
        )
        return LegacyOwner(
            channel,
            "",
            owner_root,
            root_identity=f"inode:{root_identity.device}:{root_identity.inode}",
            ancestor_identities=ancestor_identities,
        )

    migrated = runtime_module._converge_authenticated_legacy_ledger(
        channel="dev",
        registry=registry,
        ledger=ledger,
        owners=(
            host_owner("dev", root),
            host_owner("prod", foreign_root),
        ),
    )

    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert ledger.require_existing().legacy_bootstrap_complete
    assert set(migrated.leases) == {"binding-existing", "binding-foreign"}


def test_fresh_instance_state_materializes_authenticated_owner_without_legacy_settings(
    tmp_path,
) -> None:
    root = tmp_path / "existing-vault"
    root.mkdir()
    retired_root = tmp_path / "retired-vault"
    retired_root.mkdir()
    ledger = OwnershipLedger(tmp_path / "host-global")
    ledger.reserve(
        channel_id="test",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.reserve(
        channel_id="test",
        vault_binding_id="binding-retired",
        root=retired_root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-retired", _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.release_to_tombstone(
        "binding-retired", _capability=STORAGE_MUTATION_CAPABILITY
    )
    registry = VaultRegistryStore(
        tmp_path / "instance-state" / "agentic-pkm" / "vault-registry.md"
    )
    registry.load()

    materialized = runtime_module._materialize_authenticated_channel_registrations(
        channel="test",
        registry=registry,
        ledger=ledger,
        owners=(
            LegacyOwner("test", "binding-existing", root),
            LegacyOwner("prod", "binding-foreign", tmp_path / "foreign-vault"),
        ),
    )

    assert materialized.revision == 2
    assert set(materialized.registrations) == {"binding-existing"}
    assert set(materialized.removal_tombstones) == {"binding-retired"}
    registration = materialized.registrations["binding-existing"]
    assert registration.path == str(root.resolve())
    assert registration.ref == f"path:{root.resolve()}"
    assert registration.extensions["provenance"] == (
        "authenticated_legacy_owner_inventory"
    )


@pytest.mark.parametrize(
    ("inventory_binding_id", "expected_error"),
    (("binding-existing", None), ("binding-unleased", "does not match its ownership binding")),
)
def test_finish_path_materializes_authenticated_owner_on_fresh_instance_state(
    tmp_path, inventory_binding_id: str, expected_error: str | None
) -> None:
    """Finalization must materialize a fresh registry from the fenced owner receipt."""

    state_root = tmp_path / "instance-state"
    ownership_root = tmp_path / "host-global"
    state_root.mkdir(mode=0o700)
    ownership_root.mkdir(mode=0o700)
    existing_root = tmp_path / "existing-vault"
    existing_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="test",
        vault_binding_id="binding-existing",
        root=existing_root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    layout = InstanceStateLayout.for_channel(state_root, "test")
    assert VaultRegistryStore(layout.registry_path).load().revision == 0

    legacy_path = tmp_path / "missing-app-local.md"
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token="linux:" + "0" * 64,
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    inventory_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": "linux:" + "0" * 64,
                },
                "domains": domains,
                "snapshot_digests": [inventory_digest, inventory_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    proof = runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {
                        "channel_id": "test",
                        "vault_binding_id": inventory_binding_id,
                        "root": str(existing_root),
                    }
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    proof = runtime_module._bind_legacy_owner_inventory_to_proof(
        inventory_path=owner_inventory,
        quiescence_proof=proof,
        channel="test",
        host_global_root=ownership_root,
    )

    if expected_error is not None:
        with pytest.raises(runtime_module.InstanceStatePreflightError, match=expected_error):
            runtime_module._finish_instance_state_deployment(
                channel="test",
                instance_state_root=state_root,
                host_global_root=ownership_root,
                legacy_path=legacy_path,
                inventory_path=owner_inventory,
                backup_root=tmp_path / "backup",
                restore_root=None,
                quiescence_proof=proof,
            )
        rejected = VaultRegistryStore(layout.registry_path).load()
        assert rejected.revision == 0
        assert not rejected.registrations
        return

    result = runtime_module._finish_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    migrated = VaultRegistryStore(layout.registry_path).load()
    assert result["restart_fence_cleared"] is True
    assert migrated.revision == 1
    assert set(migrated.registrations) == {"binding-existing"}
    assert migrated.registrations["binding-existing"].path == str(
        existing_root.resolve()
    )


def test_finish_path_bootstraps_fresh_owner_before_authenticated_materialization(
    tmp_path,
) -> None:
    """A fresh ledger must be established before registry authentication runs."""

    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    existing_root = tmp_path / "existing-vault"
    existing_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    layout = InstanceStateLayout.for_channel(state_root, "test")
    assert VaultRegistryStore(layout.registry_path).load().revision == 0

    legacy_path = tmp_path / "missing-app-local.md"
    controller_start_token = "linux:" + "0" * 64
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    inventory_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [inventory_digest, inventory_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    proof = runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [{"channel_id": "test", "root": str(existing_root)}]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    proof = runtime_module._bind_legacy_owner_inventory_to_proof(
        inventory_path=owner_inventory,
        quiescence_proof=proof,
        channel="test",
        host_global_root=ownership_root,
    )

    result = runtime_module._finish_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    migrated = VaultRegistryStore(layout.registry_path).load()
    assert result["restart_fence_cleared"] is True
    assert Path(str(result["backup_manifest"])).is_file()
    assert migrated.revision == 1
    assert len(migrated.registrations) == 1
    binding_id = next(iter(migrated.registrations))
    snapshot = ledger.require_existing()
    assert snapshot.legacy_bootstrap_complete is True
    assert snapshot.leases[binding_id].state == "active"

    # A second fenced finish against the now-established state is an exact
    # retry: it must reuse the authenticated owner and produce another backup.
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    retry_inventory = ownership_root / "deployment-quiescence-inventory.json"
    retry_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [inventory_digest, inventory_digest],
            }
        ),
        encoding="utf-8",
    )
    retry_inventory.chmod(0o600)
    retry_proof = runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=retry_inventory,
    )
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {
                        "channel_id": "test",
                        "vault_binding_id": binding_id,
                        "root": str(existing_root),
                    }
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    retry_proof = runtime_module._bind_legacy_owner_inventory_to_proof(
        inventory_path=owner_inventory,
        quiescence_proof=retry_proof,
        channel="test",
        host_global_root=ownership_root,
    )
    retry = runtime_module._finish_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup-retry",
        restore_root=None,
        quiescence_proof=retry_proof,
    )
    assert retry["restart_fence_cleared"] is True
    assert Path(str(retry["backup_manifest"])).is_file()
    assert ledger.require_existing().leases[binding_id].state == "active"


def test_finish_path_retries_after_partial_fresh_materialization(
    tmp_path, monkeypatch
) -> None:
    """A stopped-window retry completes registrations after a partial write."""

    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    first_root = tmp_path / "first-vault"
    second_root = tmp_path / "second-vault"
    first_root.mkdir()
    second_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    layout = InstanceStateLayout.for_channel(state_root, "test")
    legacy_path = tmp_path / "missing-app-local.md"
    controller_start_token = "linux:" + "0" * 64
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    inventory_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [inventory_digest, inventory_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    proof = runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {"channel_id": "test", "root": str(first_root)},
                    {"channel_id": "test", "root": str(second_root)},
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    proof = runtime_module._bind_legacy_owner_inventory_to_proof(
        inventory_path=owner_inventory,
        quiescence_proof=proof,
        channel="test",
        host_global_root=ownership_root,
    )
    original_register = VaultRegistryStore.register
    interrupted = False

    def interrupt_after_first(registry, registration, **kwargs):
        nonlocal interrupted
        result = original_register(registry, registration, **kwargs)
        if not interrupted:
            interrupted = True
            raise OSError("injected partial materialization interruption")
        return result

    monkeypatch.setattr(VaultRegistryStore, "register", interrupt_after_first)
    with pytest.raises(OSError, match="partial materialization"):
        runtime_module._finish_instance_state_deployment(
            channel="test",
            instance_state_root=state_root,
            host_global_root=ownership_root,
            legacy_path=legacy_path,
            inventory_path=owner_inventory,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )
    assert VaultRegistryStore(layout.registry_path).load().revision == 1
    monkeypatch.setattr(VaultRegistryStore, "register", original_register)

    retry = runtime_module._finish_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup-retry",
        restore_root=None,
        quiescence_proof=proof,
    )
    migrated = VaultRegistryStore(layout.registry_path).load()
    assert retry["restart_fence_cleared"] is True
    assert Path(str(retry["backup_manifest"])).is_file()
    assert migrated.revision == 2
    assert len(migrated.registrations) == 2
    assert all(lease.state == "active" for lease in ledger.require_existing().leases.values())


@pytest.mark.parametrize("case", ("foreign", "conflicting"))
def test_finish_path_fresh_bootstrap_refuses_foreign_or_conflicting_owner_before_effects(
    tmp_path, case: str
) -> None:
    """Fresh finalization rejects foreign or colliding ownership before materialization."""

    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    current_root = tmp_path / "current-vault"
    foreign_root = tmp_path / "foreign-vault"
    current_root.mkdir()
    foreign_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    layout = InstanceStateLayout.for_channel(state_root, "test")
    legacy_path = tmp_path / "missing-app-local.md"
    controller_start_token = "linux:" + "0" * 64
    runtime_module._begin_instance_state_deployment(
        channel="test",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    inventory_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [inventory_digest, inventory_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    proof = runtime_module._prove_instance_state_quiescence(
        channel="test",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    foreign_owner = {
        "channel_id": "prod",
        "root": str(current_root if case == "conflicting" else foreign_root),
    }
    if case == "conflicting":
        foreign_owner["vault_binding_id"] = "binding-foreign"
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {"channel_id": "test", "root": str(current_root)},
                    foreign_owner,
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    proof = runtime_module._bind_legacy_owner_inventory_to_proof(
        inventory_path=owner_inventory,
        quiescence_proof=proof,
        channel="test",
        host_global_root=ownership_root,
    )

    expected_error = (
        "unbound foreign owner"
        if case == "foreign"
        else "authenticated owner does not match its ownership binding"
    )
    with pytest.raises(runtime_module.InstanceStatePreflightError, match=expected_error):
        runtime_module._finish_instance_state_deployment(
            channel="test",
            instance_state_root=state_root,
            host_global_root=ownership_root,
            legacy_path=legacy_path,
            inventory_path=owner_inventory,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )

    assert VaultRegistryStore(layout.registry_path).load().registrations == {}
    if case == "foreign":
        assert not ledger.path.exists()
        assert not ledger.key_path.exists()
    else:
        assert ledger.load().leases == {}
        assert ledger.load().legacy_bootstrap_complete is False


def test_mvr05_floor_cli_converges_established_legacy_ledger(
    tmp_path, monkeypatch
) -> None:
    """The production floor admission branch performs the full convergence path."""

    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    dev_root = tmp_path / "existing-vault"
    prod_root = tmp_path / "foreign-vault"
    dev_root.mkdir()
    prod_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    for channel, binding_id, root in (
        ("dev", "binding-existing", dev_root),
        ("prod", "binding-foreign", prod_root),
    ):
        ledger.reserve(
            channel_id=channel,
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    _rewrite_ledger_as_authenticated_v1(ledger, dev_root, prod_root)
    legacy_store = AppLocalSettingsStore(tmp_path / "app-local.md")
    legacy_store.upsert_known_vault(
        KnownVaultRef(f"path:{dev_root}", str(dev_root)),
    )

    controller_start_token = "linux:" + "0" * 64
    _begin = runtime_module._begin_instance_state_deployment
    _begin(
        channel="dev",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_store.path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    empty_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [empty_digest, empty_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    runtime_module._prove_instance_state_quiescence(
        channel="dev",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {
                        "channel_id": "dev",
                        "vault_binding_id": "",
                        "root": str(dev_root),
                    },
                    {
                        "channel_id": "prod",
                        "vault_binding_id": "binding-foreign",
                        "root": str(prod_root),
                    },
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    # The host producer captured both roots while mounted; the one-shot
    # instance-state-init process then runs without either vault mount.
    dev_root.rmdir()
    prod_root.rmdir()
    registry_path = state_root / "agentic-pkm" / "vault-registry.md"
    fence_plan = tmp_path / "mvr05-fence-plan.json"
    fence_plan.write_text(
        json.dumps(
            discover_db_producer_fence(REPO_ROOT / "docker-compose.yaml").as_payload()
        ),
        encoding="utf-8",
    )
    assert (
        runtime_module.main(
            [
                "mvr05-record-floor",
                "--channel",
                "dev",
                "--registry-path",
                str(registry_path),
                "--host-global-root",
                str(ownership_root),
                "--legacy-path",
                str(legacy_store.path),
                "--inventory-path",
                str(owner_inventory),
                "--inventory-sha256",
                hashlib.sha256(owner_inventory.read_bytes()).hexdigest(),
                "--quiescence-proof-path",
                str(ownership_root / "deployment-quiescence-proof.json"),
                "--fence-plan",
                str(fence_plan),
            ]
        )
        == 0
    )

    finish_result = runtime_module._finish_instance_state_deployment(
        channel="dev",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=legacy_store.path,
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=runtime_module._load_deployment_quiescence_proof(
            ownership_root / "deployment-quiescence-proof.json"
        ),
    )

    migrated = OwnershipLedger(ownership_root).require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete
    assert set(migrated.leases) == {"binding-existing", "binding-foreign"}
    assert VaultRegistryStore(registry_path).load().revision == 2
    assert {
        Path(item.path) for item in VaultRegistryStore(registry_path).load().registrations.values()
    } == {dev_root.resolve()}
    assert finish_result["restart_fence_cleared"] is True


@pytest.mark.parametrize(
    "digest_mode",
    ("matched", "mismatched"),
)
def test_dormant_mvr05_recovery_binds_owner_receipt_without_legacy_file(
    tmp_path, digest_mode: str
) -> None:
    """Dormant recovery binds only the producer-digested owner receipt."""

    state_root = tmp_path / "instance-state"
    state_root.mkdir(mode=0o700)
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    dev_root = tmp_path / "existing-vault"
    prod_root = tmp_path / "foreign-vault"
    dev_root.mkdir()
    prod_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    for channel, binding_id, root in (
        ("dev", "binding-existing", dev_root),
        ("prod", "binding-foreign", prod_root),
    ):
        ledger.reserve(
            channel_id=channel,
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    _rewrite_ledger_as_authenticated_v1(ledger, dev_root, prod_root)

    absent_legacy_path = tmp_path / "absent-app-local.md"
    controller_start_token = "linux:" + "0" * 64
    runtime_module._begin_instance_state_deployment(
        channel="dev",
        instance_state_root=state_root,
        host_global_root=ownership_root,
        legacy_path=absent_legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    quiescence_inventory = ownership_root / "deployment-quiescence-inventory.json"
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    empty_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    quiescence_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": {
                    "pid": os.getpid(),
                    "start_token": controller_start_token,
                },
                "domains": domains,
                "snapshot_digests": [empty_digest, empty_digest],
            }
        ),
        encoding="utf-8",
    )
    quiescence_inventory.chmod(0o600)
    runtime_module._prove_instance_state_quiescence(
        channel="dev",
        host_global_root=ownership_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = ownership_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(
            _legacy_owner_inventory(
                [
                    {
                        "channel_id": "dev",
                        "vault_binding_id": "",
                        "root": str(dev_root),
                    },
                    {
                        "channel_id": "prod",
                        "vault_binding_id": "binding-foreign",
                        "root": str(prod_root),
                    },
                ]
            )
        ),
        encoding="utf-8",
    )
    owner_inventory.chmod(0o600)
    # The runtime consumer is mount-blind; only the authenticated host
    # identity evidence in the receipt remains available to the recovery path.
    dev_root.rmdir()
    prod_root.rmdir()

    registry_path = state_root / "agentic-pkm" / "vault-registry.md"
    fence_plan = tmp_path / "mvr05-fence-plan.json"
    fence_plan.write_text(
        json.dumps(
            discover_db_producer_fence(REPO_ROOT / "docker-compose.yaml").as_payload()
        ),
        encoding="utf-8",
    )

    inventory_digest = hashlib.sha256(owner_inventory.read_bytes()).hexdigest()
    if digest_mode == "mismatched":
        inventory_digest = "0" * 64
    ledger_before = ledger.path.read_bytes()
    proof_before = (
        ownership_root / "deployment-quiescence-proof.json"
    ).read_bytes()
    inventory_before = owner_inventory.read_bytes()

    command = [
        "mvr05-record-floor",
        "--channel",
        "dev",
        "--registry-path",
        str(registry_path),
        "--host-global-root",
        str(ownership_root),
        "--legacy-path",
        str(absent_legacy_path),
        "--inventory-path",
        str(owner_inventory),
        "--inventory-sha256",
        inventory_digest,
        "--quiescence-proof-path",
        str(ownership_root / "deployment-quiescence-proof.json"),
        "--fence-plan",
        str(fence_plan),
    ]
    if digest_mode == "mismatched":
        with pytest.raises(
            runtime_module.InstanceStatePreflightError,
            match="did not converge to the expected deployed digest",
        ):
            runtime_module.main(command)
        assert ledger.path.read_bytes() == ledger_before
        assert (
            ownership_root / "deployment-quiescence-proof.json"
        ).read_bytes() == proof_before
        assert owner_inventory.read_bytes() == inventory_before
        assert VaultRegistryStore(registry_path).load().revision == 0
        assert not absent_legacy_path.exists()
        return

    assert runtime_module.main(command) == 0

    migrated = OwnershipLedger(ownership_root).require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete
    assert VaultRegistryStore(registry_path).load().revision == 1
    bound_inventory = json.loads(owner_inventory.read_text(encoding="utf-8"))
    assert bound_inventory["deployment_nonce"]
    assert bound_inventory["controller"] == {
        "pid": os.getpid(),
        "start_token": controller_start_token,
    }
    assert bound_inventory["receipt_digest"] == runtime_module._legacy_owner_receipt_digest(
        bound_inventory
    )
    bound_proof = runtime_module._load_deployment_quiescence_proof(
        ownership_root / "deployment-quiescence-proof.json"
    )
    assert bound_proof.owner_receipt_digest == bound_inventory["receipt_digest"]
    assert not absent_legacy_path.exists()

    release = runtime_module._release_instance_state_deployment_lease(
        channel="dev",
        host_global_root=ownership_root,
        controller_pid=os.getpid(),
        controller_start_token=controller_start_token,
    )
    assert release["released"] is True


def test_fresh_dormant_import_rejects_unbound_foreign_before_registry_import(
    tmp_path, monkeypatch
) -> None:
    registry = VaultRegistryStore(
        tmp_path / "instance-state" / "agentic-pkm" / "vault-registry.md"
    )
    registry.load()
    registry_before = registry.path.read_bytes()
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    ledger = OwnershipLedger(ownership_root)
    dev_root = tmp_path / "dev-vault"
    foreign_root = tmp_path / "foreign-vault"
    legacy_store = AppLocalSettingsStore(tmp_path / "app-local.md")
    legacy_store.upsert_known_vault(KnownVaultRef("path:dev", str(dev_root)))
    owners = [
        LegacyOwner("dev", "", dev_root),
        LegacyOwner("prod", "", foreign_root),
    ]
    monkeypatch.setattr(
        runtime_module,
        "_bind_legacy_owner_inventory_to_proof",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr(
        runtime_module,
        "_load_legacy_owner_inventory",
        lambda *_args, **_kwargs: owners,
    )

    for _ in range(2):
        with pytest.raises(
            runtime_module.InstanceStatePreflightError,
            match="unbound foreign owner",
        ):
            runtime_module._prepare_legacy_registry_for_mvr05_floor(
                channel="dev",
                layout=InstanceStateLayout(
                    registry.path.parent,
                    "dev",
                    registry.path,
                ),
                registry=registry,
                ledger=ledger,
                legacy_path=legacy_store.path,
                inventory_path=tmp_path / "legacy-owner-inventory.json",
                quiescence_proof=object(),
            )

        assert registry.path.read_bytes() == registry_before
        assert not ledger.path.exists()
        assert not ledger.key_path.exists()
        assert registry.load().revision == 0


def test_finalizer_routes_fresh_dormant_import_through_preflight(
    tmp_path, monkeypatch
) -> None:
    state_root = tmp_path / "instance-state"
    host_root = tmp_path / "host-global"
    host_root.mkdir(mode=0o700)
    lease_path = host_root / "deployment-public-lease.json"
    lease_path.parent.mkdir(mode=0o700, exist_ok=True)
    lease_path.write_text("placeholder", encoding="utf-8")
    legacy_path = tmp_path / "app-local.md"
    legacy_path.write_text("placeholder", encoding="utf-8")

    class Proof:
        nonce = "nonce"

        def require_valid(self, **_kwargs) -> None:
            return None

    proof = Proof()
    calls: list[dict[str, object]] = []

    monkeypatch.setattr(
        runtime_module,
        "_assert_mount_root",
        lambda path, _label: Path(path),
    )
    monkeypatch.setattr(runtime_module, "_deployment_lease_path", lambda _root: lease_path)
    monkeypatch.setattr(
        runtime_module,
        "_read_deployment_lease",
        lambda _root: {"channel_id": "dev", "phase": "active"},
    )
    monkeypatch.setattr(
        runtime_module,
        "_require_matching_compatibility_block",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(runtime_module, "_read_deployment_fence", lambda *_args: None)
    monkeypatch.setattr(
        runtime_module,
        "_bind_legacy_owner_inventory_to_proof",
        lambda **_kwargs: proof,
    )

    def guarded_preflight(**kwargs):
        calls.append(kwargs)
        raise runtime_module.InstanceStatePreflightError("preflight sentinel")

    monkeypatch.setattr(
        runtime_module,
        "_prepare_legacy_registry_for_mvr05_floor",
        guarded_preflight,
    )

    with pytest.raises(
        runtime_module.InstanceStatePreflightError,
        match="preflight sentinel",
    ):
        runtime_module._finish_instance_state_deployment_locked(
            channel="dev",
            instance_state_root=state_root,
            host_global_root=host_root,
            legacy_path=legacy_path,
            inventory_path=tmp_path / "legacy-owner-inventory.json",
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )

    assert calls and calls[0]["legacy_path"] == legacy_path
    layout = InstanceStateLayout.for_channel(state_root, "dev")
    assert VaultRegistryStore(layout.registry_path).load().revision == 0


def test_recover_missing_active_uses_authenticated_key_for_collision_check(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "recovered-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.load()

    recovered = ledger.recover_missing_active(
        channel_id="dev",
        vault_binding_id="binding-recovered",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    assert recovered.state == "active"
    assert ledger.require_existing().leases["binding-recovered"] == recovered


def _legacy_root_identity(root: Path, secret: bytes) -> tuple[str, list[str]]:
    identity = resolve_filesystem_root_identity(root.resolve(strict=False))
    primary = (
        f"inode:{identity.device}:{identity.inode}"
        if identity.materialized
        else f"path:{identity.canonical_path}"
    )
    legacy_ancestors: list[str] = []
    for ancestor in root.resolve(strict=False).parents:
        identity = resolve_filesystem_root_identity(ancestor)
        material = (
            f"inode:{identity.device}:{identity.inode}"
            if identity.materialized
            else f"path:{identity.canonical_path}"
        )
        legacy_ancestors.append(
            hmac.new(secret, material.encode("utf-8"), hashlib.sha256).hexdigest()
        )
    return (
        hmac.new(secret, primary.encode("utf-8"), hashlib.sha256).hexdigest(),
        legacy_ancestors,
    )


def _rewrite_ledger_as_authenticated_v1(
    ledger: OwnershipLedger,
    *roots: Path,
) -> bytes:
    key_payload = json.loads(ledger.key_path.read_text(encoding="utf-8"))
    secret = base64.b64decode(key_payload["secret"], validate=True)
    ancestors_by_root = dict(_legacy_root_identity(root, secret) for root in roots)
    payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    payload["schema"] = ownership_ledger_module.LEGACY_LEDGER_SCHEMA
    identity_records = [*payload["leases"].values(), *payload["tombstones"].values()]
    if payload["transfer"] is not None:
        identity_records.append(payload["transfer"])
    identity_records.extend(payload["transfer_lineage"])
    for record in identity_records:
        record["ancestor_fingerprints"] = ancestors_by_root[record["root_fingerprint"]]

    before = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    ledger.path.write_bytes(before)
    ledger.path.chmod(0o600)
    return before


def _set_v1_path_ancestor_fingerprints(
    ledger: OwnershipLedger,
    binding_id: str,
    root: Path,
    *,
    omit_one: bool = False,
    alter_one: bool = False,
) -> None:
    key_payload = json.loads(ledger.key_path.read_text(encoding="utf-8"))
    secret = base64.b64decode(key_payload["secret"], validate=True)
    path_ancestors = sorted(
        f"path:{ancestor}" for ancestor in root.resolve(strict=False).parents
    )
    fingerprints = [
        hmac.new(secret, identity.encode("utf-8"), hashlib.sha256).hexdigest()
        for identity in path_ancestors
    ]
    if omit_one:
        fingerprints = fingerprints[:-1]
    if alter_one:
        fingerprints[0] = "f" * 64

    payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    payload["leases"][binding_id]["ancestor_fingerprints"] = fingerprints
    ledger.path.write_text(json.dumps(payload), encoding="utf-8")
    ledger.path.chmod(0o600)


def test_existing_ancestor_fingerprints_converge_before_new_representation_is_required(
    tmp_path,
) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    original = ledger.activate(
        "binding-existing",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    legacy_bytes = _rewrite_ledger_as_authenticated_v1(ledger, root)

    migrated = ledger.require_registry_consistency(
        channel_id="dev",
        registrations={"binding-existing": root},
        tombstones={},
        transfer_lineage=(),
        global_live_owners=(LegacyOwner("dev", "binding-existing", root),),
    )

    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.leases["binding-existing"].channel_id == original.channel_id
    assert migrated.leases["binding-existing"].root_fingerprint == original.root_fingerprint
    assert migrated.leases["binding-existing"].sealed_root == original.sealed_root
    assert (
        migrated.leases["binding-existing"].ancestor_fingerprints == original.ancestor_fingerprints
    )
    assert ledger.path.read_bytes() != legacy_bytes


def test_mount_blind_legacy_ancestor_tampering_fails_closed_before_migration(
    tmp_path,
) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    _rewrite_ledger_as_authenticated_v1(ledger, root)
    payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    payload["leases"]["binding-existing"]["ancestor_fingerprints"][0] = "f" * 64
    ledger.path.write_text(json.dumps(payload), encoding="utf-8")
    ledger.path.chmod(0o600)
    before = ledger.path.read_bytes()
    root_identity = resolve_filesystem_root_identity(root)
    owner = LegacyOwner(
        "dev",
        "binding-existing",
        root,
        root_identity=(
            f"inode:{root_identity.device}:{root_identity.inode}"
        ),
        ancestor_identities=tuple(
            f"path:{ancestor}" for ancestor in root.resolve(strict=False).parents
        ),
    )
    root.rmdir()

    with pytest.raises(LedgerError, match="owner fields are not registry-authenticated"):
        ledger.require_registry_consistency(
            channel_id="dev",
            registrations={"binding-existing": None},
            tombstones={},
            transfer_lineage=(),
            global_live_owners=(owner,),
            require_materialized_roots=False,
        )

    assert ledger.path.read_bytes() == before


def test_mount_blind_v1_partial_path_ancestor_evidence_fails_closed(
    tmp_path,
) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    key_payload = json.loads(ledger.key_path.read_text(encoding="utf-8"))
    secret = base64.b64decode(key_payload["secret"], validate=True)
    payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    payload["schema"] = ownership_ledger_module.LEGACY_LEDGER_SCHEMA
    payload["leases"]["binding-existing"]["ancestor_fingerprints"] = [
        hmac.new(
            secret,
            f"path:{ancestor}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        for ancestor in root.resolve(strict=False).parents
    ][:-1]
    ledger.path.write_text(json.dumps(payload), encoding="utf-8")
    ledger.path.chmod(0o600)
    before = ledger.path.read_bytes()
    root_identity = resolve_filesystem_root_identity(root)
    owner = LegacyOwner(
        "dev",
        "binding-existing",
        root,
        root_identity=f"inode:{root_identity.device}:{root_identity.inode}",
        ancestor_identities=tuple(
            f"path:{ancestor}" for ancestor in root.resolve(strict=False).parents
        ),
    )
    root.rmdir()

    with pytest.raises(LedgerError, match="owner fields are not registry-authenticated"):
        ledger.require_registry_consistency(
            channel_id="dev",
            registrations={"binding-existing": None},
            tombstones={},
            transfer_lineage=(),
            global_live_owners=(owner,),
            require_materialized_roots=False,
        )

    assert ledger.path.read_bytes() == before


def test_fresh_legacy_bootstrap_rejects_missing_binding_before_write(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    ledger = OwnershipLedger(ownership_root)
    ledger.load()
    before = ledger.path.read_bytes()

    with pytest.raises(LedgerError, match="binding identity is required"):
        ledger.bootstrap_legacy_owners(
            [LegacyOwner("prod", "", tmp_path / "foreign-vault")],
            inventory_complete=True,
            writers_drained=True,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )

    assert ledger.path.read_bytes() == before


def test_v1_schema_accepts_an_already_converged_ancestor_representation(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    expected = ledger.require_existing()
    payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    payload["schema"] = ownership_ledger_module.LEGACY_LEDGER_SCHEMA
    ledger.path.write_text(json.dumps(payload), encoding="utf-8")
    ledger.path.chmod(0o600)

    migrated = ledger.require_registry_consistency(
        channel_id="dev",
        registrations={"binding-existing": root},
        tombstones={},
        transfer_lineage=(),
        global_live_owners=(LegacyOwner("dev", "binding-existing", root),),
    )
    assert migrated.schema == expected.schema
    assert migrated.leases == expected.leases
    assert migrated.tombstones == expected.tombstones
    assert migrated.transfer == expected.transfer
    assert migrated.transfer_lineage == expected.transfer_lineage
    assert migrated.legacy_bootstrap_complete


def test_v1_namespace_legacy_proof_uses_only_portable_ancestors(tmp_path, monkeypatch) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    legacy_bytes = _rewrite_ledger_as_authenticated_v1(ledger, root)
    payload = json.loads(legacy_bytes)
    stored_ancestors = payload["leases"]["binding-existing"]["ancestor_fingerprints"]
    stored_ancestors.append("f" * 64)
    ledger.path.write_text(json.dumps(payload), encoding="utf-8")
    ledger.path.chmod(0o600)
    monkeypatch.setattr(ownership_ledger_module, "LEGACY_PORTABLE_ROOTS", (tmp_path,))

    migrated = ledger.require_registry_consistency(
        channel_id="dev",
        registrations={"binding-existing": root},
        tombstones={},
        transfer_lineage=(),
        global_live_owners=(LegacyOwner("dev", "binding-existing", root),),
    )

    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.leases["binding-existing"].ancestor_fingerprints == ledger.require_existing().leases[
        "binding-existing"
    ].ancestor_fingerprints


def test_populated_registry_finalization_migrates_authenticated_v1_ledger(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "prod")
    runtime = runtime_module.InstanceRegistryRuntime.for_paths(
        layout, tmp_path / "host-global"
    )
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, owner_inventory = establish_authority_window(runtime, tmp_path / "window")
    _rewrite_ledger_as_authenticated_v1(runtime.ledger, root)

    finish_authority_window(runtime, tmp_path / "window", proof, owner_inventory)

    migrated = runtime.ledger.require_existing()
    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete


def test_mount_blind_finalization_migrates_authenticated_v1_ledger_with_receipt_identity(
    tmp_path,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "prod")
    runtime = runtime_module.InstanceRegistryRuntime.for_paths(
        layout, tmp_path / "host-global"
    )
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, owner_inventory = establish_authority_window(runtime, tmp_path / "window")
    _rewrite_ledger_as_authenticated_v1(runtime.ledger, root)

    result = runtime_module._finish_instance_state_deployment(
        channel="prod",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        inventory_path=owner_inventory,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    assert result["restart_fence_cleared"] is True
    assert runtime.ledger.require_existing().legacy_bootstrap_complete


def test_authenticated_v1_rotation_journal_is_converged_and_consumed(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    _rewrite_ledger_as_authenticated_v1(ledger, root)
    ledger.rotation_path.write_text(
        json.dumps(
            {
                "schema": ownership_ledger_module.ROTATION_SCHEMA,
                "key": json.loads(ledger.key_path.read_text(encoding="utf-8")),
                "ledger": json.loads(ledger.path.read_text(encoding="utf-8")),
            }
        ),
        encoding="utf-8",
    )
    ledger.rotation_path.chmod(0o600)

    resolved = ledger.resolve_live_owner_bindings(
        (LegacyOwner("dev", None, root),),
        allow_legacy=True,
    )

    assert resolved[0].vault_binding_id == "binding-existing"
    assert ledger.rotation_path.exists()

    migrated = ledger.require_registry_consistency(
        channel_id="dev",
        registrations={"binding-existing": root},
        tombstones={},
        transfer_lineage=(),
        global_live_owners=(LegacyOwner("dev", "binding-existing", root),),
    )

    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.legacy_bootstrap_complete
    assert not ledger.rotation_path.exists()
    assert ledger.require_existing() == migrated


def test_v1_tampered_owner_fields_are_not_migrated(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    payload = json.loads(_rewrite_ledger_as_authenticated_v1(ledger, root))
    payload["leases"]["binding-existing"]["channel_id"] = "prod"
    before = json.dumps(payload).encode()
    ledger.path.write_bytes(before)
    ledger.path.chmod(0o600)

    with pytest.raises(LedgerError, match="owner fields are not registry-authenticated"):
        ledger.require_registry_consistency(
            channel_id="dev",
            registrations={"binding-existing": root},
            tombstones={},
            transfer_lineage=(),
            global_live_owners=(LegacyOwner("dev", "binding-existing", root),),
        )

    assert ledger.path.read_bytes() == before


def test_v1_coherent_owner_rename_is_not_migrated(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "existing-vault"
    root.mkdir()
    renamed_root = tmp_path / "renamed-vault"
    renamed_root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="dev",
        vault_binding_id="binding-existing",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-existing", _capability=STORAGE_MUTATION_CAPABILITY)
    payload = json.loads(_rewrite_ledger_as_authenticated_v1(ledger, root))
    lease = payload["leases"].pop("binding-existing")
    lease["channel_id"] = "prod"
    lease["vault_binding_id"] = "binding-renamed"
    payload["leases"]["binding-renamed"] = lease
    before = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    ledger.path.write_bytes(before)
    ledger.path.chmod(0o600)

    with pytest.raises(LedgerError, match="owner fields are not registry-authenticated"):
        ledger.require_registry_consistency(
            channel_id="prod",
            registrations={"binding-renamed": renamed_root},
            tombstones={},
            transfer_lineage=(),
            global_live_owners=(LegacyOwner("prod", "binding-renamed", renamed_root),),
        )

    assert ledger.path.read_bytes() == before


def test_v1_transfer_tombstone_uses_authenticated_destination_lineage(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    root = tmp_path / "transferred-vault"
    root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    ledger.reserve(
        channel_id="test",
        vault_binding_id="binding-source",
        root=root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate("binding-source", _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.begin_transfer(
        source_binding_id="binding-source",
        destination_channel_id="dev",
        destination_binding_id="binding-destination",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate_transfer(_capability=STORAGE_MUTATION_CAPABILITY)
    current = ledger.require_existing()
    lineage = current.transfer_lineage[0]
    _rewrite_ledger_as_authenticated_v1(ledger, root)

    from scripts import instance_state_writer_inventory as writer_inventory

    identity, ancestors, legacy_ancestors = writer_inventory._owner_identity_material(
        root, domain="dev", source="test"
    )
    destination_owner = LegacyOwner(
        "dev",
        "binding-destination",
        root,
        identity,
        tuple(sorted(ancestors)),
        legacy_ancestors,
    )
    retired_source = LegacyOwner(
        "test",
        "binding-source",
        root,
        identity,
        tuple(sorted(ancestors)),
        legacy_ancestors,
    )

    migrated = ledger.require_registry_consistency(
        channel_id="dev",
        registrations={"binding-destination": root},
        tombstones={},
        transfer_lineage=(
            {
                "ownership_transfer_id": lineage.transfer_id,
                "source_channel_id": lineage.source_channel_id,
                "source_binding_id": lineage.source_binding_id,
                "destination_channel_id": lineage.destination_channel_id,
                "destination_binding_id": lineage.destination_binding_id,
            },
        ),
        global_live_owners=(destination_owner,),
        global_retired_owners=(retired_source,),
        require_materialized_roots=False,
    )

    assert migrated.schema == ownership_ledger_module.LEDGER_SCHEMA
    assert migrated.leases["binding-destination"].channel_id == "dev"
    assert migrated.tombstones["binding-source"].channel_id == "test"


def test_valid_v1_rotation_journal_recovers_all_authority_surfaces(tmp_path) -> None:
    ownership_root = tmp_path / "host-global"
    ownership_root.mkdir(mode=0o700)
    roots = tuple(tmp_path / name for name in ("live", "transferred", "pending-transfer"))
    for root in roots:
        root.mkdir()
    ledger = OwnershipLedger(ownership_root)
    for channel_id, binding_id, root in (
        ("dev", "binding-live", roots[0]),
        ("test", "binding-source", roots[1]),
        ("dev", "binding-pending-source", roots[2]),
    ):
        ledger.reserve(
            channel_id=channel_id,
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.begin_transfer(
        source_binding_id="binding-source",
        destination_channel_id="prod",
        destination_binding_id="binding-destination",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger.activate_transfer(_capability=STORAGE_MUTATION_CAPABILITY)
    ledger.begin_transfer(
        source_binding_id="binding-pending-source",
        destination_channel_id="test",
        destination_binding_id="binding-pending-destination",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    original = ledger.require_existing()
    _rewrite_ledger_as_authenticated_v1(ledger, *roots)
    journal_payload = {
        "schema": ownership_ledger_module.ROTATION_SCHEMA,
        "key": json.loads(ledger.key_path.read_text(encoding="utf-8")),
        "ledger": json.loads(ledger.path.read_text(encoding="utf-8")),
    }
    ledger.rotation_path.write_text(json.dumps(journal_payload), encoding="utf-8")
    ledger.rotation_path.chmod(0o600)
    before_key = ledger.key_path.read_bytes()
    before_ledger = ledger.path.read_bytes()
    before_journal = ledger.rotation_path.read_bytes()

    with pytest.raises(LedgerError, match="requires fenced registry authority"):
        ledger.require_existing()
    assert ledger.key_path.read_bytes() == before_key
    assert ledger.path.read_bytes() == before_ledger
    assert ledger.rotation_path.read_bytes() == before_journal
    assert original.schema == ownership_ledger_module.LEDGER_SCHEMA


def test_malformed_or_unknown_ledger_state_refuses_without_reset(tmp_path) -> None:
    def write_private_json(path: Path, payload: object) -> bytes:
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o600)
        return path.read_bytes()

    def prepared_ledger(case: str) -> tuple[OwnershipLedger, bytes, bytes]:
        ownership_root = tmp_path / case / "host-global"
        ownership_root.mkdir(parents=True, mode=0o700)
        root = tmp_path / case / "vault"
        root.mkdir()
        ledger = OwnershipLedger(ownership_root)
        ledger.reserve(
            channel_id="dev",
            vault_binding_id="binding-existing",
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(
            "binding-existing",
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        _rewrite_ledger_as_authenticated_v1(ledger, root)
        return ledger, ledger.path.read_bytes(), ledger.key_path.read_bytes()

    malformed, _, malformed_key = prepared_ledger("malformed")
    malformed.path.write_bytes(b"{not-json\n")
    malformed_before = malformed.path.read_bytes()
    with pytest.raises(LedgerError, match="ownership ledger is invalid"):
        malformed.require_existing()
    assert malformed.path.read_bytes() == malformed_before
    assert malformed.key_path.read_bytes() == malformed_key

    unknown, unknown_before, unknown_key = prepared_ledger("unknown")
    unknown_payload = json.loads(unknown_before)
    unknown_payload["schema"] = "agentic-pkm.host-ownership-ledger.v999"
    unknown.path.write_text(json.dumps(unknown_payload), encoding="utf-8")
    unknown.path.chmod(0o600)
    unknown_before = unknown.path.read_bytes()
    with pytest.raises(LedgerError, match="ownership ledger is invalid"):
        unknown.require_existing()
    assert unknown.path.read_bytes() == unknown_before
    assert unknown.key_path.read_bytes() == unknown_key

    for case, field, value in (
        ("boolean-generation", "generation", True),
        ("integer-key-id", "key_id", 7),
        ("string-bootstrap-marker", "legacy_bootstrap_complete", "false"),
    ):
        malformed_scalar, malformed_scalar_before, malformed_scalar_key = prepared_ledger(case)
        malformed_scalar_payload = json.loads(malformed_scalar_before)
        malformed_scalar_payload[field] = value
        malformed_scalar_before = write_private_json(
            malformed_scalar.path,
            malformed_scalar_payload,
        )
        with pytest.raises(LedgerError, match="ownership ledger is invalid"):
            malformed_scalar.require_existing()
        assert malformed_scalar.path.read_bytes() == malformed_scalar_before
        assert malformed_scalar.key_path.read_bytes() == malformed_scalar_key

    for case, field, value in (
        ("malformed-key-id", "key_id", 7),
        ("malformed-key-generation", "generation", True),
    ):
        malformed_key, malformed_key_ledger, malformed_key_before = prepared_ledger(case)
        malformed_key_payload = json.loads(malformed_key_before)
        malformed_key_payload[field] = value
        malformed_key_before = write_private_json(
            malformed_key.key_path,
            malformed_key_payload,
        )
        with pytest.raises(LedgerKeyError, match="protected ownership key is invalid"):
            malformed_key.require_existing()
        assert malformed_key.path.read_bytes() == malformed_key_ledger
        assert malformed_key.key_path.read_bytes() == malformed_key_before

    malformed_journal, malformed_journal_ledger, malformed_journal_key = prepared_ledger(
        "malformed-journal"
    )
    journal_payload = {
        "schema": ownership_ledger_module.ROTATION_SCHEMA,
        "key": json.loads(malformed_journal_key),
        "ledger": json.loads(malformed_journal_ledger),
    }
    journal_payload["key"]["generation"] = True
    journal_payload["ledger"]["generation"] = True
    journal_before = write_private_json(
        malformed_journal.rotation_path,
        journal_payload,
    )
    with pytest.raises(LedgerKeyError, match="ownership key rotation journal is invalid"):
        malformed_journal.require_existing()
    assert malformed_journal.path.read_bytes() == malformed_journal_ledger
    assert malformed_journal.key_path.read_bytes() == malformed_journal_key
    assert malformed_journal.rotation_path.read_bytes() == journal_before

    unknown_state, unknown_state_before, unknown_state_key = prepared_ledger("unknown-state")
    unknown_state_payload = json.loads(unknown_state_before)
    unknown_state_payload["leases"]["binding-existing"]["state"] = "foreign"
    unknown_state.path.write_text(json.dumps(unknown_state_payload), encoding="utf-8")
    unknown_state.path.chmod(0o600)
    unknown_state_before = unknown_state.path.read_bytes()
    with pytest.raises(
        LedgerError,
        match="ownership ledger is invalid",
    ):
        unknown_state.require_existing()
    assert unknown_state.path.read_bytes() == unknown_state_before
    assert unknown_state.key_path.read_bytes() == unknown_state_key

    malformed_authority, malformed_authority_before, malformed_authority_key = prepared_ledger(
        "malformed-authority"
    )
    malformed_authority_payload = json.loads(malformed_authority_before)
    malformed_authority_payload["leases"]["binding-existing"]["channel_id"] = 7
    malformed_authority.path.write_text(json.dumps(malformed_authority_payload), encoding="utf-8")
    malformed_authority.path.chmod(0o600)
    malformed_authority_before = malformed_authority.path.read_bytes()
    with pytest.raises(
        LedgerError,
        match="ownership ledger is invalid",
    ):
        malformed_authority.require_existing()
    assert malformed_authority.path.read_bytes() == malformed_authority_before
    assert malformed_authority.key_path.read_bytes() == malformed_authority_key

    tampered_ancestor, tampered_ancestor_before, tampered_ancestor_key = prepared_ledger(
        "tampered-ancestor"
    )
    tampered_ancestor_payload = json.loads(tampered_ancestor_before)
    tampered_ancestor_payload["leases"]["binding-existing"]["ancestor_fingerprints"][0] = (
        "0" * 64
    )
    tampered_ancestor_before = write_private_json(
        tampered_ancestor.path,
        tampered_ancestor_payload,
    )
    with pytest.raises(
        LedgerError,
        match="owner fields are not registry-authenticated",
    ):
        tampered_ancestor.require_registry_consistency(
            channel_id="dev",
            registrations={
                "binding-existing": tampered_ancestor.path.parent.parent / "vault"
            },
            tombstones={},
            transfer_lineage=(),
            global_live_owners=(
                LegacyOwner(
                    "dev",
                    "binding-existing",
                    tampered_ancestor.path.parent.parent / "vault",
                ),
            ),
        )
    assert tampered_ancestor.path.read_bytes() == tampered_ancestor_before
    assert tampered_ancestor.key_path.read_bytes() == tampered_ancestor_key

    unauthenticated, unauthenticated_before, unauthenticated_key = prepared_ledger(
        "unauthenticated"
    )
    unauthenticated_payload = json.loads(unauthenticated_before)
    unauthenticated_payload["leases"]["binding-existing"]["sealed_root"] = "tampered"
    unauthenticated.path.write_text(json.dumps(unauthenticated_payload), encoding="utf-8")
    unauthenticated.path.chmod(0o600)
    unauthenticated_before = unauthenticated.path.read_bytes()

    with pytest.raises(
        LedgerError,
        match="legacy ownership ledger requires fenced registry authority",
    ):
        unauthenticated.require_existing()
    assert unauthenticated.path.read_bytes() == unauthenticated_before
    assert unauthenticated.key_path.read_bytes() == unauthenticated_key


@pytest.mark.parametrize("missing_artifact", ["ledger", "key"])
def test_floor_producer_does_not_recreate_lost_established_authority(
    tmp_path, monkeypatch, missing_artifact
) -> None:
    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    assert runtime_module.main(command) == 0
    ledger = OwnershipLedger(host_global_root)
    missing_path = ledger.path if missing_artifact == "ledger" else ledger.key_path
    surviving_path = ledger.key_path if missing_artifact == "ledger" else ledger.path
    surviving_before = surviving_path.read_bytes()
    missing_path.unlink()

    with pytest.raises(LedgerKeyError):
        runtime_module.main(command)

    assert not missing_path.exists()
    assert surviving_path.read_bytes() == surviving_before
    assert VaultRegistryStore(registry_path).load().revision == 1


def test_floor_producer_resumes_revision_zero_key_only_initialization(
    tmp_path, monkeypatch
) -> None:
    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    assert VaultRegistryStore(registry_path).load().revision == 0
    ledger = OwnershipLedger(host_global_root)
    seeded = ledger.load()
    ledger.path.unlink()

    assert runtime_module.main(command) == 0

    resumed = ledger.require_existing()
    assert (resumed.key_id, resumed.generation) == (seeded.key_id, seeded.generation)
    assert VaultRegistryStore(registry_path).load().revision == 1


def test_floor_producer_rejects_revision_zero_ledger_without_key(
    tmp_path, monkeypatch
) -> None:
    command, registry_path, host_global_root = _floor_command(tmp_path, monkeypatch)
    assert VaultRegistryStore(registry_path).load().revision == 0
    ledger = OwnershipLedger(host_global_root)
    ledger.load()
    ledger.key_path.unlink()

    with pytest.raises(LedgerKeyError, match="without its protected key"):
        runtime_module.main(command)

    assert ledger.path.is_file()
    assert not ledger.key_path.exists()
    assert VaultRegistryStore(registry_path).load().revision == 0


def test_fence_inventory_covers_every_enabled_db_outbox_process(tmp_path) -> None:
    compose_path = REPO_ROOT / "docker-compose.yaml"
    plan = discover_db_producer_fence(compose_path)
    compose = yaml.safe_load(compose_path.read_text())
    discovered = {
        name
        for name, service in compose["services"].items()
        if (
            "db" in (service.get("depends_on") or {})
            and (service.get("labels") or {}).get(
                "com.agentic-pkm.mvr05.db-role"
            ) in {"client", "migration-runner"}
        )
    }
    assert set(plan.db_clients) == discovered
    assert "source-identity-db-witness" not in plan.db_clients
    assert set(plan.stopped_services) | {plan.migration_runner} == discovered
    for service_name in plan.stopped_services:
        environment = compose["services"][service_name].get("environment") or {}
        if isinstance(environment, list):
            environment = {
                str(item).split("=", 1)[0]: str(item).split("=", 1)[-1]
                for item in environment
            }
        assert "INSTANCE_VAULT_REGISTRY_PATH" in environment, service_name
        assert "INSTANCE_OWNERSHIP_ROOT" in environment, service_name

    changed = yaml.safe_load(compose_path.read_text())
    changed["services"]["unfenced-writer"] = {
        "command": ["python", "-m", "app.some_writer"],
        "depends_on": {"db": {"condition": "service_healthy"}},
    }
    changed_path = tmp_path / "docker-compose.yaml"
    changed_path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    with pytest.raises(Mvr05CutoverError, match="lacks one valid"):
        discover_db_producer_fence(changed_path)

    changed["services"]["unfenced-writer"]["labels"] = {
        "com.agentic-pkm.mvr05.db-role": "client"
    }
    changed_path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    changed_plan = discover_db_producer_fence(changed_path)
    assert "unfenced-writer" in changed_plan.stopped_services

    del changed["services"]["migrate"]
    changed_path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    with pytest.raises(Mvr05CutoverError, match="exactly one migration runner"):
        discover_db_producer_fence(changed_path)


def test_compatibility_translator_keeps_existing_producers_live_without_legacy_rows(
    tmp_path, monkeypatch
) -> None:
    registry, root = _active_runtime(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    class Cursor:
        def fetchone(self):
            return ("stored-id",)

    class Conn:
        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params
            return Cursor()

        def commit(self):
            return None

    event = new_event(event_type="test.compatibility", payload={"value": 1})
    outbox.write_outbox_event(event, conn=Conn(), idempotency_key="legacy-key")
    params = captured["params"]
    assert isinstance(params, tuple)
    assert params[6] == "binding-a"
    assert "legacy-compatibility-binding" not in params
    stored = params[2]
    assert '"vault_binding_id":"binding-a"' in stored
    assert f'"vault_root":"{root}"' in stored
    assert '"binding_authority":"allow"' in stored
    assert '"binding_authorization_epoch":' in stored
    assert f'"binding_revision":{registry.load().revision}' in stored


def test_deployment_begin_refuses_when_admission_lock_is_held(
    tmp_path, monkeypatch, capsys
) -> None:
    """#6733: a held admission lock is a finite, value-free refusal, never an indefinite wait."""

    import fcntl
    import time

    state_root = tmp_path / "instance-state"
    ownership_root = tmp_path / "host-global"
    state_root.mkdir(mode=0o700)
    ownership_root.mkdir(mode=0o700)
    monkeypatch.setattr(runtime_module, "DEPLOYMENT_BEGIN_ADMISSION_TIMEOUT_S", 0.5)
    lock_path = ownership_root / "deployment-admission.lock"
    holder = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        code = runtime_module.main(
            [
                "deployment-begin",
                "--channel", "test",
                "--instance-state-root", str(state_root),
                "--host-global-root", str(ownership_root),
                "--legacy-path", str(tmp_path / "absent-app-local.md"),
                "--controller-pid", str(os.getpid()),
                "--controller-start-token", "linux:" + "0" * 64,
            ]
        )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)

    assert code == 1
    assert 0.4 <= elapsed < 5.0
    output = capsys.readouterr().out.strip()
    assert json.loads(output) == {
        "channel": "test",
        "outcome": "refused",
        "prepared": False,
        "reason": "deployment_admission_busy",
    }
    assert str(tmp_path) not in output and str(os.getpid()) not in output
    # No lease or fence was installed, and no instance-state layout was created.
    assert not runtime_module._deployment_lease_path(ownership_root).exists()
    assert not runtime_module._legacy_deployment_lease_path(ownership_root).exists()
    assert not runtime_module._any_deployment_lease_exists(ownership_root)
    assert sorted(path.name for path in ownership_root.iterdir()) == ["deployment-admission.lock"]
    assert list(state_root.iterdir()) == []
