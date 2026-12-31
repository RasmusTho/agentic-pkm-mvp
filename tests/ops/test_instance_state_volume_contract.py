from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

import scripts.instance_state_writer_inventory as writer_inventory
import app.instance.instance_state as instance_state_module
import app.instance.ownership_ledger as ownership_ledger_module
import app.instance.runtime as runtime_module

from app.instance.binding_effect_lease import BindingEffectLeaseManager
from app.instance.instance_state import (
    DeploymentQuiescenceProof,
    InstanceStateBackup,
    InstanceStateLayout,
    InstanceStatePreflightError,
    LegacyRegistryFinalExport,
    preflight_instance_state,
    validate_registry_disjoint_from_content,
)
from app.instance.ownership_ledger import LegacyOwner, LedgerCollisionError, LedgerError
from app.instance.filesystem_identity import FilesystemIdentityError, FilesystemRootIdentity
from app.instance.runtime import (
    InstanceRegistryRuntime,
    _begin_instance_state_deployment,
    _bind_legacy_owner_inventory_to_proof,
    _deployment_fence_path,
    _deployment_lease_path,
    _finish_instance_state_deployment,
    _load_legacy_owner_inventory,
    _materialize_authenticated_channel_registrations,
    _recover_lost_ownership_lease,
    _preflight_runtime,
    _prove_instance_state_quiescence,
)
from tests.helpers.runtime_identity import runtime_reachable_test_root
from app.instance.vault_registry import (
    AppLocalSettingsStore,
    CapabilityNotReadyError,
    KnownVaultRef,
    RegistryActivationProof,
    RegistryError,
    VaultRegistration,
    VaultRegistryStore,
)
from app.release_channels.channel_isolation_preflight import _load_compose
from app.vault.manager import VaultManager
from scripts.instance_state_writer_inventory import (
    InventoryError,
    PF_KTHREAD,
    _linux_record,
    _parse_linux_stat,
    _parse_macos_ps_row,
)
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY


REPO_ROOT = Path(__file__).resolve().parents[2]
WRITER_INVENTORY_HELPER = REPO_ROOT / "scripts/instance_state_writer_inventory.py"


def _compose_volume_source(volume: str | dict[str, object]) -> str:
    if isinstance(volume, str):
        return volume.split(":", 1)[0]
    source = volume.get("source")
    assert isinstance(source, str)
    return source


def _render_effective_instance_state_init_volumes(overlay_name: str) -> list[str | dict[str, object]]:
    """Return the one-shot mount list after the deploy-selected overlay.

    Compose adds service volumes from an overlay unless a later declaration
    replaces the same target. This narrow renderer is sufficient for the two
    vault overlays: it preserves base mounts and includes any overlay mounts
    declared specifically for ``instance-state-init``.
    """

    base = _load_compose(REPO_ROOT / "docker-compose.yaml")
    overlay = _load_compose(REPO_ROOT / overlay_name)
    volumes = list(base["services"]["instance-state-init"]["volumes"])
    init_overlay = overlay.get("services", {}).get("instance-state-init", {})
    volumes.extend(init_overlay.get("volumes", []))
    return volumes


def test_instance_state_init_effective_compose_rejects_broad_and_selected_vault_mounts() -> None:
    """#5249: deploy-selected overlays cannot widen the one-shot boundary."""

    for overlay_name, selected_source in (
        ("docker-compose.full-host-vault.yml", "DEPLOY_VAULT_CONTAINER_ROOT"),
        ("docker-compose.legacy-vault.yml", "VAULT_HOST_ROOT"),
    ):
        sources = {
            _compose_volume_source(volume)
            for volume in _render_effective_instance_state_init_volumes(overlay_name)
        }

        assert "/Users" not in sources
        assert "/Volumes" not in sources
        assert not any(selected_source in source for source in sources)


def _legacy_owner_inventory_payload(
    owners: list[dict[str, str]],
    *,
    inventory_complete: bool = True,
    writers_drained: bool = True,
    validated_after_quiescence: bool = True,
) -> dict[str, object]:
    owner_identities = []
    for owner in owners:
        root = Path(owner["root"])
        if root.is_dir():
            metadata = os.stat(root)
            identity = f"inode:{metadata.st_dev}:{metadata.st_ino}"
            ancestor_identities = sorted(
                f"path:{ancestor}" for ancestor in root.resolve().parents
            )
        else:
            identity = f"missing:{hashlib.sha256(str(root).encode()).hexdigest()}"
            ancestor_identities = []
        owner_identities.append(
            {
                "channel_id": owner["channel_id"],
                "root": owner["root"],
                "identity": identity,
                "ancestor_identities": ancestor_identities,
            }
        )
    source_evidence = {
        "docker": [],
        "config": [],
        "owners": owners,
        "owner_identities": owner_identities,
    }
    source_digest = hashlib.sha256(
        json.dumps(source_evidence, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "schema": "agentic-pkm.legacy-owner-inventory.v1",
        "inventory_complete": inventory_complete,
        "writers_drained": writers_drained,
        "source_probe_count": 2,
        "validated_after_quiescence": validated_after_quiescence,
        "source_digest": source_digest,
        "source_evidence": source_evidence,
        "owners": owners,
    }


def _empty_docker_path(tmp_path: Path) -> str:
    fake_bin = tmp_path / "docker-bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        "case \"${1:-}\" in\n"
        "  ps) exit 0 ;;\n"
        "  inspect) printf '[]\\n'; exit 0 ;;\n"
        "  *) exit 64 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    return f"{fake_bin}:{os.environ['PATH']}"


def _isolated_native_inventory_helper(tmp_path: Path) -> tuple[Path, Path]:
    """Run the production CLI with a finite test census of real process identities.

    Docker already has a test census. This replaces only native enumeration,
    retaining real PID/start/group reads, writer classification and both probes.
    The declared PID file is reread each probe so actual fixture races remain visible.
    No production flag or environment-based census bypass is introduced.
    """
    pids_path = tmp_path / "fixture-native-pids.json"
    pids_path.write_text("[]", encoding="utf-8")
    helper = tmp_path / "fixture_inventory_helper.py"
    helper.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from scripts import instance_state_writer_inventory as inventory\n"
        "def fixture_processes(*, linux_boot_id=None):\n"
        "    controller = int(sys.argv[sys.argv.index('--controller-pid') + 1])\n"
        f"    declared = json.loads(Path({str(pids_path)!r}).read_text())\n"
        "    pids = sorted({controller, os.getpid(), *declared})\n"
        "    return [inventory._record_for_pid(pid, linux_boot_id=linux_boot_id) for pid in pids]\n"
        "inventory._native_processes = fixture_processes\n"
        "raise SystemExit(inventory.main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    return helper, pids_path


def _persistent_native_error_inventory_helper(tmp_path: Path) -> Path:
    """Run the production CLI with a persistent native enumeration failure."""
    helper = tmp_path / "persistent_native_error_inventory_helper.py"
    helper.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from scripts import instance_state_writer_inventory as inventory\n"
        "def fail_native(*, linux_boot_id=None):\n"
        "    del linux_boot_id\n"
        "    raise inventory.InventoryError('native process enumeration failed')\n"
        "inventory._native_processes = fail_native\n"
        "raise SystemExit(inventory.main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    return helper


def _controller_token(pid: int, *, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(
        [
            sys.executable,
            str(WRITER_INVENTORY_HELPER),
            "controller-token",
            "--pid",
            str(pid),
        ],
        env=env,
        text=True,
    ).strip()


def _write_blocking_launcher(tmp_path: Path, name: str = "start_full_system.sh") -> Path:
    script = tmp_path / name
    script.write_text(
        "#!/usr/bin/env bash\n"
        "printf 'R'\n"
        "IFS= read -r _\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _start_blocking_launcher(
    script: Path, *, separate_session: bool
) -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        [str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=separate_session,
    )
    assert process.stdout is not None
    assert process.stdout.read(1) == b"R"
    return process


def _stop_blocking_launcher(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    assert process.stdin is not None
    process.stdin.write(b"\n")
    process.stdin.flush()
    process.wait(timeout=5)


def _run_quiescence_helper(
    tmp_path: Path,
    *,
    controller_pid: int,
    controller_token: str,
    env: dict[str, str] | None = None,
    inventory_helper: Path = WRITER_INVENTORY_HELPER,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    output = tmp_path / "inventory.json"
    result = subprocess.run(
        [
            sys.executable,
            str(inventory_helper),
            "prove-quiescent",
            "--controller-pid",
            str(controller_pid),
            "--controller-start-token",
            controller_token,
            "--output",
            str(output),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output


def _write_empty_quiescence_inventory(*, host_global_root: Path) -> Path:
    lease = json.loads(
        _deployment_lease_path(host_global_root).read_text(encoding="utf-8")
    )
    controller = lease["controller"]
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    inventory = host_global_root / "deployment-quiescence-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": controller,
                "controller_namespace_digest": "0" * 64,
                "domains": domains,
                "snapshot_digests": [digest, digest],
            }
        ),
        encoding="utf-8",
    )
    os.chmod(inventory, 0o600)
    return inventory


def _prove_empty_quiescence(
    *, channel: str, host_global_root: Path
) -> DeploymentQuiescenceProof:
    inventory = _write_empty_quiescence_inventory(
        host_global_root=host_global_root
    )
    return _prove_instance_state_quiescence(
        channel=channel,
        host_global_root=host_global_root,
        inventory_path=inventory,
    )


def _durable_test_quiescence_proof(
    tmp_path: Path, channel: str
) -> DeploymentQuiescenceProof:
    root = tmp_path / f"{channel}-proof"
    root.mkdir(mode=0o700)
    lease_path = root / "deployment-host-global-lease.json"
    nonce = f"{channel}-test-nonce"
    inventory_digest = hashlib.sha256(channel.encode()).hexdigest()
    lease_path.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v3",
                "channel_id": channel,
                "nonce": nonce,
                "phase": "proved",
                "inventory_digest": inventory_digest,
                "all_consumers_stopped": True,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(lease_path, 0o600)
    return DeploymentQuiescenceProof(
        channel_id=channel,
        nonce=nonce,
        inventory_digest=inventory_digest,
        lease_path=lease_path,
    )


def _canonical_test_quiescence_authority(
    *,
    layout: InstanceStateLayout,
    host_global_root: Path,
    legacy_path: Path,
    owners: list[dict[str, str]],
) -> tuple[DeploymentQuiescenceProof, Path]:
    layout.root.parent.mkdir(parents=True, exist_ok=True)
    host_global_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(host_global_root, 0o700)
    _begin_instance_state_deployment(
        channel=layout.channel_id,
        instance_state_root=layout.root.parent,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token="linux:" + "0" * 64,
    )
    proof = _prove_empty_quiescence(
        channel=layout.channel_id,
        host_global_root=host_global_root,
    )
    owner_inventory = host_global_root / "legacy-owner-inventory.json"
    owner_inventory.write_text(
        json.dumps(_legacy_owner_inventory_payload(owners)),
        encoding="utf-8",
    )
    os.chmod(owner_inventory, 0o600)
    return (
        _bind_legacy_owner_inventory_to_proof(
            inventory_path=owner_inventory,
            quiescence_proof=proof,
            channel=layout.channel_id,
            host_global_root=host_global_root,
        ),
        owner_inventory,
    )


def _current_registry_owners(
    runtime: InstanceRegistryRuntime,
) -> list[dict[str, str]]:
    return [
        {
            "channel_id": runtime.layout.channel_id,
            "vault_binding_id": binding_id,
            "root": registration.path,
        }
        for binding_id, registration in runtime.registry.load().registrations.items()
    ]


def _create_canonical_backup(
    *,
    runtime: InstanceRegistryRuntime,
    backup_root: Path,
    legacy_path: Path,
) -> tuple[DeploymentQuiescenceProof, Path]:
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=runtime.ledger.root,
        legacy_path=legacy_path,
        owners=_current_registry_owners(runtime),
    )
    InstanceStateBackup(runtime.layout, runtime.ledger).create(
        backup_root,
        quiescence_proof=proof,
        owner_receipt_path=owner_receipt,
    )
    return proof, owner_receipt


def _refresh_backup_checksums(backup_root: Path) -> None:
    manifest_path = backup_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["checksums"] = {
        name: hashlib.sha256((backup_root / name).read_bytes()).hexdigest()
        for name in manifest["checksums"]
    }
    manifest["registry_checksum"] = manifest["checksums"]["vault-registry.md"]
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.chmod(manifest_path, 0o600)


def _clear_test_deployment_authority(
    *, layout: InstanceStateLayout, host_global_root: Path
) -> None:
    for path in (
        _deployment_lease_path(host_global_root),
        host_global_root / "deployment-host-global-lease.json",
        host_global_root / "deployment-quiescence-inventory.json",
        host_global_root / "deployment-quiescence-proof.json",
        host_global_root / "legacy-owner-inventory.json",
        _deployment_fence_path(host_global_root, layout.channel_id),
    ):
        path.unlink(missing_ok=True)


def _linux_stat_fixture(
    pid: int,
    *,
    state: str = "S",
    flags: int = 0,
    ppid: int = 1,
    pgid: int | None = None,
    start_ticks: int = 456,
) -> str:
    fields = ["0"] * 20
    fields[0] = state
    fields[1] = str(ppid)
    fields[2] = str(pid if pgid is None else pgid)
    fields[6] = str(flags)
    fields[19] = str(start_ticks)
    return f"{pid} (fixture worker) {' '.join(fields)}"


def _scripted_linux_read(values):
    iterator = iter(values)

    def read(_pid: int):
        value = next(iterator)
        if isinstance(value, BaseException):
            raise value
        return value

    return read


def _install_linux_proc_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stats,
    cmdlines,
    executables=None,
    gone: bool = False,
) -> None:
    monkeypatch.setattr(
        writer_inventory,
        "_read_linux_stat",
        _scripted_linux_read(stats),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_read_linux_cmdline",
        _scripted_linux_read(cmdlines),
    )
    if executables is not None:
        monkeypatch.setattr(
            writer_inventory,
            "_read_linux_exe",
            _scripted_linux_read(executables),
        )
    monkeypatch.setattr(writer_inventory, "_linux_pid_is_gone", lambda _pid: gone)


def test_mvr01a_schema_activation_requires_rollback_capability(tmp_path) -> None:
    registry_path = tmp_path / "vault-registry.md"
    store = VaultRegistryStore(registry_path)
    store.register(
        VaultRegistration("binding-a", "path:/a", "/a"),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    with pytest.raises(CapabilityNotReadyError, match="MVR-01B rollback exporter/transformer"):
        store.require_authoritative_activation(RegistryActivationProof())

    with pytest.raises(CapabilityNotReadyError, match="MVR-01C authority cutover"):
        store.require_authoritative_activation(
            RegistryActivationProof(
                rollback_exporter=True,
                rollback_transformer=True,
                previous_image_preflight=True,
            )
        )

    assert store.load().authority == "dormant"

    legacy_path = tmp_path / "app-local.md"
    vault_path = tmp_path / "vault"
    manager = VaultManager(app_local_store=AppLocalSettingsStore(legacy_path))
    manager.initialize_vault(vault_path, remember=True)
    assert AppLocalSettingsStore(legacy_path).load().known_vaults
    assert VaultRegistryStore(registry_path).load().revision == 1


def test_deployment_finish_keeps_fence_through_mvr05_floor_and_backup() -> None:
    """The stopped window carries authenticated convergence through finalization."""

    deployment = (REPO_ROOT / "scripts/lib/instance_state_deployment.sh").read_text()
    floor = deployment.index("python -m app.instance.runtime mvr05-record-floor")
    assert '--inventory-path "${inventory_path}"' in deployment[floor : floor + 700]
    assert '--inventory-sha256 "${owner_inventory_sha256}"' in deployment[
        floor : floor + 700
    ]
    assert floor < deployment.index("settings-rebind-install-dormant", floor)
    assert deployment.index("settings-rebind-install-dormant", floor) < deployment.index(
        "python -m app.instance.runtime deployment-finish", floor
    )


def test_legacy_registry_export_happens_after_writer_quiescence(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    legacy = AppLocalSettingsStore(tmp_path / "legacy" / "app-local.md")
    manager = VaultManager(app_local_store=legacy)
    manager.initialize_vault(tmp_path / "vault-one", remember=True)
    exporter = LegacyRegistryFinalExport(layout)
    diagnostic = exporter.capture_diagnostic_snapshot(legacy.path)
    manager.initialize_vault(tmp_path / "vault-two", remember=True)

    with pytest.raises(InstanceStatePreflightError, match="quiescence proof"):
        exporter.export_final_after_stop(
            legacy.path,
            quiescence_proof=None,
            host_global_root=tmp_path / "host-global",
            owner_receipt_path=tmp_path / "host-global" / "legacy-owner-inventory.json",
        )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=tmp_path / "host-global",
        legacy_path=legacy.path,
        owners=[],
    )
    final = exporter.export_final_after_stop(
        legacy.path,
        quiescence_proof=proof,
        host_global_root=tmp_path / "host-global",
        owner_receipt_path=owner_receipt,
    )
    assert final.fingerprint != diagnostic.fingerprint

    legacy.upsert_known_vault(KnownVaultRef("racing", str(tmp_path / "racing")))
    with pytest.raises(InstanceStatePreflightError, match="changed after final export"):
        exporter.import_final_export(
            final,
            quiescence_proof=proof,
            host_global_root=tmp_path / "host-global",
            owner_receipt_path=owner_receipt,
        )

    repo_root = Path(__file__).resolve().parents[2]
    deploy = (repo_root / "scripts/deploy_channel.sh").read_text(encoding="utf-8")
    start = (repo_root / "scripts/start_full_system.sh").read_text(encoding="utf-8")
    producer = (repo_root / "scripts/lib/instance_state_deployment.sh").read_text(
        encoding="utf-8"
    )
    assert "prepare_instance_state_deployment compose" in deploy
    assert "prepare_instance_state_deployment run_docker_compose" in start
    assert producer.index("deployment-begin") < producer.index(
        'stop "${mvr05_stop_service_args[@]}"'
    )
    assert producer.index('stop "${mvr05_stop_service_args[@]}"') < producer.index(
        "deployment-finish"
    )
    assert "deployment-prove" in producer
    assert "probe_count" in WRITER_INVENTORY_HELPER.read_text(encoding="utf-8")


def _prepare_lost_lease_runtime(tmp_path: Path):
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "dev")
    host_global_root = tmp_path / "host-global"
    root = tmp_path / "vault"
    root.mkdir()
    runtime = InstanceRegistryRuntime.for_paths(layout, host_global_root)
    registration = runtime._new_registration(root, vault_binding_id="binding-dev")
    runtime.registry.register(
        registration,
        expected_revision=runtime.registry.load().revision,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    runtime.ledger.load()
    legacy = tmp_path / "legacy-app-local.md"
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=legacy,
        owners=[
            {
                "channel_id": "dev",
                "vault_binding_id": "binding-dev",
                "root": str(root),
            }
        ],
    )
    return runtime, proof, owner_receipt


def test_fenced_lost_lease_recovery_restores_single_registered_owner(tmp_path) -> None:
    runtime, proof, owner_receipt = _prepare_lost_lease_runtime(tmp_path)
    result = _recover_lost_ownership_lease(
        channel="dev",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=runtime.ledger.root,
        backup_root=tmp_path / "backup",
        quiescence_proof_path=runtime.ledger.root / "deployment-quiescence-proof.json",
        owner_receipt_path=owner_receipt,
        vault_binding_id="binding-dev",
    )
    assert result["recovered"] is True
    assert result["backup_verified"] is True
    assert runtime.ledger.active_owner("binding-dev") is not None
    assert (tmp_path / "backup" / "manifest.json").is_file()


def test_fenced_lost_lease_recovery_rejects_non_unique_owner(tmp_path) -> None:
    runtime, proof, owner_receipt = _prepare_lost_lease_runtime(tmp_path)
    (tmp_path / "foreign-vault").mkdir()
    runtime.ledger.reserve(
        channel_id="test",
        vault_binding_id="foreign-binding",
        root=tmp_path / "foreign-vault",
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and path.name != "bootstrap.lock"
    }
    with pytest.raises(InstanceStatePreflightError, match="unambiguous owner inventory"):
        _recover_lost_ownership_lease(
            channel="dev",
            instance_state_root=runtime.layout.root.parent,
            host_global_root=runtime.ledger.root,
            backup_root=tmp_path / "backup",
            quiescence_proof_path=runtime.ledger.root / "deployment-quiescence-proof.json",
            owner_receipt_path=owner_receipt,
            vault_binding_id="binding-dev",
        )
    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and path.name != "bootstrap.lock"
    } == before


def test_diagnostic_export_cannot_be_imported_as_final_authority_without_mutation(
    tmp_path,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "prod")
    legacy = AppLocalSettingsStore(tmp_path / "legacy" / "app-local.md")
    legacy.upsert_known_vault(KnownVaultRef("path:one", str(tmp_path / "one")))
    exporter = LegacyRegistryFinalExport(layout)
    diagnostic = exporter.capture_diagnostic_snapshot(legacy.path)
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }

    with pytest.raises(InstanceStatePreflightError, match="final export authority"):
        exporter.import_final_export(diagnostic)

    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    } == before


def test_final_import_rejects_copied_quiescence_authority_without_mutation(
    tmp_path,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "prod")
    legacy = AppLocalSettingsStore(tmp_path / "legacy" / "app-local.md")
    legacy.upsert_known_vault(KnownVaultRef("path:one", str(tmp_path / "one")))
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=tmp_path / "host-global",
        legacy_path=legacy.path,
        owners=[],
    )
    exporter = LegacyRegistryFinalExport(layout)
    final_export = exporter.export_final_after_stop(
        legacy.path,
        quiescence_proof=proof,
        host_global_root=tmp_path / "host-global",
        owner_receipt_path=owner_receipt,
    )
    copied_root = tmp_path / "copied-authority"
    copied_root.mkdir(mode=0o700)
    copied_lease = copied_root / "deployment-host-global-lease.json"
    assert proof.lease_path is not None
    copied_lease.write_bytes(proof.lease_path.read_bytes())
    os.chmod(copied_lease, 0o600)
    copied_proof = replace(proof, lease_path=copied_lease)
    protected_roots = (layout.root, tmp_path / "host-global")
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    }

    with pytest.raises(InstanceStatePreflightError, match="canonical quiescence authority"):
        exporter.import_final_export(
            final_export,
            quiescence_proof=copied_proof,
            host_global_root=tmp_path / "host-global",
            owner_receipt_path=owner_receipt,
        )

    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    } == before


@pytest.mark.parametrize("operation", ["import", "preserve"])
def test_final_import_rejects_rewritten_final_export_without_mutation(
    tmp_path, operation: str
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "prod")
    layout.ensure()
    registry = VaultRegistryStore(layout.registry_path)
    registry.load()
    host_global_root = tmp_path / "host-global"
    ledger = InstanceRegistryRuntime.for_paths(
        layout,
        host_global_root,
    ).ledger
    ledger.load()
    legacy = AppLocalSettingsStore(tmp_path / "legacy" / "app-local.md")
    legacy.upsert_known_vault(KnownVaultRef("path:one", str(tmp_path / "one")))
    replacement = AppLocalSettingsStore(tmp_path / "replacement" / "app-local.md")
    replacement.upsert_known_vault(
        KnownVaultRef("path:forged", str(tmp_path / "forged"))
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=legacy.path,
        owners=[],
    )
    exporter = LegacyRegistryFinalExport(layout)
    with pytest.raises(InstanceStatePreflightError, match="canonical quiescence authority"):
        exporter.export_final_after_stop(
            replacement.path,
            quiescence_proof=proof,
            host_global_root=host_global_root,
            owner_receipt_path=owner_receipt,
        )
    final_export = exporter.export_final_after_stop(
        legacy.path,
        quiescence_proof=proof,
        host_global_root=host_global_root,
        owner_receipt_path=owner_receipt,
    )
    replacement_payload = replacement.path.read_bytes()
    rewritten = replace(
        final_export,
        source_path=replacement.path.resolve(),
        payload=replacement_payload,
        fingerprint=hashlib.sha256(replacement_payload).hexdigest(),
    )
    payload_rewritten = replace(
        final_export,
        payload=replacement_payload,
        fingerprint=hashlib.sha256(replacement_payload).hexdigest(),
    )
    revision_before = registry.load().revision
    generation_before = ledger.load().generation
    scalar_before = legacy.path.read_bytes()
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }

    for candidate, diagnostic in (
        (rewritten, "canonical quiescence authority"),
        (payload_rewritten, "final export binding"),
    ):
        mutation = (
            exporter.import_final_export
            if operation == "import"
            else exporter.preserve_final_export
        )
        with pytest.raises(InstanceStatePreflightError, match=diagnostic):
            mutation(
                candidate,
                quiescence_proof=proof,
                host_global_root=host_global_root,
                owner_receipt_path=owner_receipt,
            )

    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    } == before
    assert registry.load().revision == revision_before
    assert ledger.load().generation == generation_before
    assert legacy.path.read_bytes() == scalar_before
    assert not ledger.rotation_path.exists()


def test_deployment_producer_imports_final_state_bootstraps_owners_and_backs_up(
    tmp_path,
) -> None:
    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_store = AppLocalSettingsStore(tmp_path / "legacy" / "app-local.md")
    manager = VaultManager(app_local_store=legacy_store)
    first = tmp_path / "vault-one"
    second = tmp_path / "vault-two"
    manager.initialize_vault(first, remember=True)

    diagnostic = _begin_instance_state_deployment(
        channel="test",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_store.path,
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    fence = _deployment_fence_path(host_global_root, "test")
    assert fence.is_file()
    with pytest.raises(RegistryError, match="host-global deployment lease"):
        _preflight_runtime(
            channel="test",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            consumer="api",
        )

    # This post-diagnostic write represents the last old-image update. Only
    # the export captured after the wrapper stops writers may be imported.
    manager.initialize_vault(second, remember=True)
    inventory_path = host_global_root / "legacy-owner-inventory.json"
    inventory_path.write_text(
        json.dumps(
            _legacy_owner_inventory_payload(
                [
                    {"channel_id": "test", "root": str(first)},
                    {"channel_id": "test", "root": str(second)},
                ]
            )
        ),
        encoding="utf-8",
    )
    os.chmod(inventory_path, 0o600)
    receipt = _finish_instance_state_deployment(
        channel="test",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_store.path,
        inventory_path=inventory_path,
        backup_root=host_global_root / "backups" / "test" / "latest",
        restore_root=None,
        quiescence_proof=_prove_empty_quiescence(
            channel="test", host_global_root=host_global_root
        ),
    )

    assert receipt["final_fingerprint"] != diagnostic["diagnostic_fingerprint"]
    assert receipt["restart_fence_cleared"] is True
    assert not fence.exists()
    assert not _deployment_lease_path(host_global_root).exists()
    layout = InstanceStateLayout.for_channel(instance_state_root, "test")
    registry = VaultRegistryStore(layout.registry_path).load()
    assert {Path(item.path) for item in registry.registrations.values()} == {
        first.resolve(),
        second.resolve(),
    }
    ledger = InstanceRegistryRuntime.for_paths(
        layout,
        host_global_root,
        initialize_layout=False,
    ).ledger.load()
    assert ledger.legacy_bootstrap_complete is True
    assert set(ledger.leases) == set(registry.registrations)
    backup_manifest = Path(str(receipt["backup_manifest"]))
    assert backup_manifest.is_file()
    assert {
        "legacy-final-export.md",
        "legacy-final-export.md.sha256",
    } <= json.loads(backup_manifest.read_text(encoding="utf-8"))["checksums"].keys()
    assert _preflight_runtime(
        channel="test",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        consumer="api",
    ) == 0


def test_deployment_producer_keeps_restart_fenced_on_incomplete_inventory(
    tmp_path,
) -> None:
    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_path = tmp_path / "missing-legacy.md"
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory_path = host_global_root / "legacy-owner-inventory.json"
    inventory_path.write_text(
        json.dumps(_legacy_owner_inventory_payload([], inventory_complete=False)),
        encoding="utf-8",
    )
    os.chmod(inventory_path, 0o600)

    with pytest.raises(InstanceStatePreflightError, match="complete drained"):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            legacy_path=legacy_path,
            inventory_path=inventory_path,
            backup_root=host_global_root / "backups" / "prod" / "latest",
            restore_root=None,
            quiescence_proof=_prove_empty_quiescence(
                channel="prod", host_global_root=host_global_root
            ),
        )

    assert _deployment_fence_path(host_global_root, "prod").is_file()
    assert not (host_global_root / "ownership-ledger.json").exists()
    assert not (host_global_root / "ownership-key.json").exists()


def test_deployment_begin_recovers_partial_authority_creation(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    original_write = runtime_module._write_private_json

    def interrupt_fence(path, payload):
        if path.name == "deployment-prod-restart-fence.json":
            raise OSError("injected fence write interruption")
        return original_write(path, payload)

    monkeypatch.setattr(runtime_module, "_write_private_json", interrupt_fence)
    with pytest.raises(OSError, match="injected fence"):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=999_999_998,
            controller_start_token=f"linux:{'1' * 64}",
        )
    monkeypatch.setattr(runtime_module, "_write_private_json", original_write)

    recovered = _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )
    lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    assert recovered["deployment_nonce"] == lease["nonce"]
    assert recovered["controller"] == lease["controller"] == {
        "pid": 456,
        "start_token": f"linux:{'2' * 64}",
    }


def test_deployment_begin_adopts_root_only_claim_from_dead_controller(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    original_write = runtime_module._write_private_json

    def interrupt_public_lease(path, payload):
        if path == _deployment_lease_path(ownership):
            raise OSError("injected public lease write interruption")
        return original_write(path, payload)

    monkeypatch.setattr(
        runtime_module, "_write_private_json", interrupt_public_lease
    )
    with pytest.raises(OSError, match="injected public lease"):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=999_999_998,
            controller_start_token=f"linux:{'1' * 64}",
        )
    root_lease_path = ownership / "deployment-host-global-lease.json"
    stranded = json.loads(root_lease_path.read_text(encoding="utf-8"))
    assert not _deployment_lease_path(ownership).exists()

    monkeypatch.setattr(runtime_module, "_write_private_json", original_write)
    recovered = _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )

    public_lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    root_lease = json.loads(root_lease_path.read_text(encoding="utf-8"))
    assert recovered["deployment_nonce"] == stranded["nonce"]
    assert public_lease["nonce"] == root_lease["nonce"] == stranded["nonce"]
    assert recovered["controller"] == public_lease["controller"] == {
        "pid": 456,
        "start_token": f"linux:{'2' * 64}",
    }
    assert root_lease == runtime_module._compatibility_block_payload(
        public_lease
    )


def test_deployment_begin_preserves_root_only_claim_from_live_controller(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    original_write = runtime_module._write_private_json

    def interrupt_public_lease(path, payload):
        if path == _deployment_lease_path(ownership):
            raise OSError("injected public lease write interruption")
        return original_write(path, payload)

    monkeypatch.setattr(
        runtime_module, "_write_private_json", interrupt_public_lease
    )
    with pytest.raises(OSError, match="injected public lease"):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=os.getpid(),
            controller_start_token=_controller_token(os.getpid()),
        )
    root_lease_path = ownership / "deployment-host-global-lease.json"
    before = root_lease_path.read_bytes()
    monkeypatch.setattr(runtime_module, "_write_private_json", original_write)

    with pytest.raises(
        InstanceStatePreflightError,
        match="compatibility block controller is active",
    ):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=456,
            controller_start_token=f"linux:{'2' * 64}",
        )
    assert root_lease_path.read_bytes() == before
    assert not _deployment_lease_path(ownership).exists()


def test_deployment_release_resumes_root_only_cleanup(
    tmp_path,
    monkeypatch,
) -> None:
    ownership = tmp_path / "ownership"
    public_root = ownership / "deployment-public"
    public_root.mkdir(parents=True)
    controller = {
        "pid": 456,
        "start_token": f"linux:{'2' * 64}",
    }
    cleanup_result = {
        "channel": "test",
        "restart_fence_cleared": True,
        "aborted": True,
    }
    root_lease = ownership / "deployment-host-global-lease.json"
    root_lease.write_text(
        json.dumps(
            {
                "schema": (
                    "agentic-pkm.host-deployment-compatibility-block.v1"
                ),
                "channel_id": "test",
                "nonce": "n" * 32,
                "compatibility_v3_nonce": "n" * 32,
                "phase": "cleanup",
                "controller": controller,
                "legacy_path": str(tmp_path / "legacy.md"),
                "result": cleanup_result,
            }
        ),
        encoding="utf-8",
    )
    root_lease.chmod(0o600)

    @contextmanager
    def unlocked(_root):
        yield

    @contextmanager
    def no_native_operation(_root):
        yield lambda: None

    monkeypatch.setattr(
        runtime_module, "_assert_mount_root", lambda root, _label: root
    )
    monkeypatch.setattr(
        runtime_module,
        "_require_completed_dormant_ownership_preparation",
        lambda _root: None,
    )
    monkeypatch.setattr(
        runtime_module, "_deployment_admission_locked", unlocked
    )
    monkeypatch.setattr(
        "app.instance.legacy_owner_recovery.native_operation_refusal",
        no_native_operation,
    )

    receipt = runtime_module._release_instance_state_deployment_lease(
        channel="test",
        host_global_root=ownership,
        controller_pid=controller["pid"],
        controller_start_token=controller["start_token"],
    )

    assert receipt == cleanup_result | {
        "released": True,
        "reason": "already-in-cleanup",
    }
    assert not root_lease.exists()


def test_deployment_begin_migrates_a_dead_legacy_claim_without_bypassing_it(
    tmp_path,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    legacy_lease = ownership / "deployment-host-global-lease.json"
    legacy_lease.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v2",
                "channel_id": "prod",
                "nonce": "legacy-claimed",
                "phase": "claimed",
                "controller": {
                    "pid": 999_999_996,
                    "start_token": f"linux:{'1' * 64}",
                },
            }
        ),
        encoding="utf-8",
    )
    legacy_lease.chmod(0o600)

    recovered = _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )

    compatibility_block = json.loads(
        legacy_lease.read_text(encoding="utf-8")
    )
    assert (
        compatibility_block["schema"]
        == "agentic-pkm.host-deployment-compatibility-block.v1"
    )
    current_lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    assert current_lease["schema"] == "agentic-pkm.host-deployment-lease.v3"
    assert recovered["deployment_nonce"] == current_lease["nonce"]
    assert recovered["controller"] == current_lease["controller"]


def test_deployment_begin_rejects_a_live_legacy_controller(
    tmp_path,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    legacy_lease = ownership / "deployment-host-global-lease.json"
    legacy_lease.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v2",
                "channel_id": "prod",
                "nonce": "legacy-live",
                "phase": "claimed",
                "controller": {
                    "pid": os.getpid(),
                    "start_token": _controller_token(os.getpid()),
                },
            }
        ),
        encoding="utf-8",
    )
    legacy_lease.chmod(0o600)

    with pytest.raises(
        InstanceStatePreflightError,
        match="legacy host-global deployment controller is active",
    ):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=456,
            controller_start_token=f"linux:{'2' * 64}",
        )
    assert legacy_lease.is_file()
    assert not _deployment_lease_path(ownership).exists()


def test_legacy_claim_migration_recovers_after_v3_fence_publication(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    legacy_lease = ownership / "deployment-host-global-lease.json"
    legacy_lease.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v2",
                "channel_id": "prod",
                "nonce": "legacy-claimed",
                "phase": "claimed",
                "controller": {
                    "pid": 999_999_994,
                    "start_token": f"linux:{'1' * 64}",
                },
            }
        ),
        encoding="utf-8",
    )
    legacy_lease.chmod(0o600)
    original_replace = runtime_module._replace_private_json
    interrupted = False

    def interrupt_legacy_replacement(path, payload):
        nonlocal interrupted
        if (
            path == legacy_lease
            and payload.get("schema")
            == "agentic-pkm.host-deployment-compatibility-block.v1"
            and not interrupted
        ):
            interrupted = True
            raise OSError("injected compatibility block interruption")
        return original_replace(path, payload)

    monkeypatch.setattr(
        runtime_module,
        "_replace_private_json",
        interrupt_legacy_replacement,
    )
    with pytest.raises(OSError, match="injected compatibility block"):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=456,
            controller_start_token=f"linux:{'2' * 64}",
        )
    current_lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    current_fence = json.loads(
        _deployment_fence_path(ownership, "prod").read_text(
            encoding="utf-8"
        )
    )
    assert current_fence["deployment_nonce"] == current_lease["nonce"]
    assert (
        json.loads(legacy_lease.read_text(encoding="utf-8"))["schema"]
        == "agentic-pkm.host-deployment-lease.v2"
    )
    monkeypatch.setattr(
        runtime_module,
        "_replace_private_json",
        original_replace,
    )

    recovered = _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )
    assert recovered["deployment_nonce"] == current_lease["nonce"]
    assert (
        json.loads(legacy_lease.read_text(encoding="utf-8"))["schema"]
        == "agentic-pkm.host-deployment-compatibility-block.v1"
    )
    assert _deployment_lease_path(ownership).is_file()


def test_deployment_begin_reconciles_a_stale_fence_after_adoption_interruption(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=999_999_997,
        controller_start_token=f"linux:{'1' * 64}",
    )
    original_replace = runtime_module._replace_private_json
    interrupted = False

    def interrupt_fence_replace(path, payload):
        nonlocal interrupted
        if (
            path.name == "deployment-prod-restart-fence.json"
            and not interrupted
        ):
            interrupted = True
            raise OSError("injected fence replacement interruption")
        return original_replace(path, payload)

    monkeypatch.setattr(
        runtime_module,
        "_replace_private_json",
        interrupt_fence_replace,
    )
    with pytest.raises(OSError, match="injected fence replacement"):
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            controller_pid=456,
            controller_start_token=f"linux:{'2' * 64}",
        )
    monkeypatch.setattr(
        runtime_module,
        "_replace_private_json",
        original_replace,
    )

    recovered = _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )
    lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    assert recovered["deployment_nonce"] == lease["nonce"]
    assert recovered["controller"] == lease["controller"]


def test_quiescence_proof_rejects_pre_admitted_scalar_runtime(
    tmp_path,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    runtime_lock = (
        ownership / "deployment-public" / "scalar-rollback-runtime.lock"
    )
    runtime_lock.touch(mode=0o600, exist_ok=True)
    descriptor = os.open(runtime_lock, os.O_RDONLY)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    try:
        with pytest.raises(
            InstanceStatePreflightError,
            match="scalar rollback runtime is still admitted",
        ):
            _prove_empty_quiescence(
                channel="prod",
                host_global_root=ownership,
            )
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    proof = _prove_empty_quiescence(
        channel="prod",
        host_global_root=ownership,
    )
    proof.require_valid(channel_id="prod")


def test_quiescence_proof_preserves_a_late_live_legacy_claim(
    tmp_path,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=456,
        controller_start_token=f"linux:{'2' * 64}",
    )
    current_lease_bytes = _deployment_lease_path(ownership).read_bytes()
    fence_path = _deployment_fence_path(ownership, "prod")
    fence_bytes = fence_path.read_bytes()
    legacy_lease = ownership / "deployment-host-global-lease.json"
    legacy_lease.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v2",
                "channel_id": "prod",
                "nonce": "late-live-v2",
                "phase": "claimed",
                "controller": {
                    "pid": os.getpid(),
                    "start_token": _controller_token(os.getpid()),
                },
            }
        ),
        encoding="utf-8",
    )
    legacy_lease.chmod(0o600)

    with pytest.raises(
        InstanceStatePreflightError,
        match="root deployment compatibility block does not match",
    ):
        _prove_empty_quiescence(
            channel="prod",
            host_global_root=ownership,
        )
    assert legacy_lease.is_file()
    assert _deployment_lease_path(ownership).read_bytes() == current_lease_bytes
    assert fence_path.read_bytes() == fence_bytes


def test_quiescence_proof_recovers_publication_after_proved_lease(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    empty_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    inventory = ownership / "deployment-quiescence-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": lease["controller"],
                "domains": domains,
                "snapshot_digests": [empty_digest, empty_digest],
            }
        ),
        encoding="utf-8",
    )
    inventory.chmod(0o600)
    original_write = runtime_module._write_private_json

    def interrupt_proof(path, payload):
        if path.name == "deployment-quiescence-proof.json":
            raise OSError("injected proof publication interruption")
        return original_write(path, payload)

    monkeypatch.setattr(runtime_module, "_write_private_json", interrupt_proof)
    with pytest.raises(OSError, match="injected proof publication"):
        _prove_instance_state_quiescence(
            channel="prod",
            host_global_root=ownership,
            inventory_path=inventory,
        )
    proved_lease_bytes = _deployment_lease_path(ownership).read_bytes()
    proved_lease = json.loads(proved_lease_bytes)
    assert proved_lease["phase"] == "proved"
    assert not (ownership / "deployment-quiescence-proof.json").exists()
    monkeypatch.setattr(runtime_module, "_write_private_json", original_write)

    capsys.readouterr()
    assert runtime_module.main(
        [
            "deployment-prove",
            "--channel",
            "prod",
            "--host-global-root",
            str(ownership),
            "--inventory-path",
            str(inventory),
        ]
    ) == 0
    recovered = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert recovered["nonce"] == proved_lease["nonce"]
    assert recovered["inventory_digest"] == proved_lease["inventory_digest"]

    inventory.write_text(
        inventory.read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    with pytest.raises(
        InstanceStatePreflightError,
        match="complete two-pass host-wide quiescence inventory",
    ):
        _prove_instance_state_quiescence(
            channel="prod",
            host_global_root=ownership,
            inventory_path=inventory,
        )
    assert _deployment_lease_path(ownership).read_bytes() == proved_lease_bytes


def test_quiescence_proof_retries_transient_truncated_inventory(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory = _write_empty_quiescence_inventory(host_global_root=ownership)
    original_read_bytes = Path.read_bytes
    truncated_reads = 0

    def read_with_transient_projection(path: Path) -> bytes:
        nonlocal truncated_reads
        if path == inventory and truncated_reads == 0:
            truncated_reads += 1
            return b'{"schema":"agentic-pkm.host-deployment-quiescence.v2"'
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_with_transient_projection)

    proof = _prove_instance_state_quiescence(
        channel="prod",
        host_global_root=ownership,
        inventory_path=inventory,
    )

    assert truncated_reads == 1
    assert proof.channel_id == "prod"
    assert json.loads(_deployment_lease_path(ownership).read_text())["phase"] == "proved"


def test_quiescence_proof_serializes_claim_adoption_from_its_first_read(
    tmp_path,
    monkeypatch,
) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=999_999_993,
        controller_start_token=f"linux:{'1' * 64}",
    )
    first_lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    domains = {domain: [] for domain in ("dev", "native", "prod", "test")}
    empty_digest = hashlib.sha256(
        json.dumps(domains, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    stale_inventory = ownership / "stale-quiescence-inventory.json"
    stale_inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v2",
                "inventory_complete": True,
                "all_consumers_stopped": True,
                "probe_count": 2,
                "controller": first_lease["controller"],
                "controller_namespace_digest": "0" * 64,
                "domains": domains,
                "snapshot_digests": [empty_digest, empty_digest],
            }
        ),
        encoding="utf-8",
    )
    stale_inventory.chmod(0o600)
    entered_after_first_read = threading.Event()
    release_stale_prove = threading.Event()
    adoption_started = threading.Event()
    adoption_finished = threading.Event()
    failures: list[BaseException] = []
    proofs: list[DeploymentQuiescenceProof] = []
    adoptions: list[dict[str, object]] = []
    original_read = runtime_module._read_deployment_lease
    prove_thread: threading.Thread
    read_count = 0

    def held_read(root):
        nonlocal read_count
        result = original_read(root)
        if threading.current_thread() is prove_thread:
            read_count += 1
            if read_count == 1:
                entered_after_first_read.set()
                assert release_stale_prove.wait(timeout=5)
        return result

    monkeypatch.setattr(
        runtime_module,
        "_read_deployment_lease",
        held_read,
    )

    def stale_prove() -> None:
        try:
            proofs.append(_prove_instance_state_quiescence(
                channel="prod",
                host_global_root=ownership,
                inventory_path=stale_inventory,
            ))
        except BaseException as exc:
            failures.append(exc)

    def adopt() -> None:
        adoption_started.set()
        try:
            adoptions.append(_begin_instance_state_deployment(
                channel="prod",
                instance_state_root=state,
                host_global_root=ownership,
                legacy_path=tmp_path / "legacy.md",
                controller_pid=456,
                controller_start_token=f"linux:{'2' * 64}",
            ))
        except BaseException as exc:
            failures.append(exc)
        finally:
            adoption_finished.set()

    prove_thread = threading.Thread(target=stale_prove)
    adopt_thread = threading.Thread(target=adopt)
    prove_thread.start()
    try:
        assert entered_after_first_read.wait(timeout=5)
        # The publication owns admission already, not only at its final write.
        # This real nonblocking probe deterministically proves the lock while
        # an ordinary takeover queues behind the paused first read.
        with (ownership / "deployment-admission.lock").open("rb") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        adopt_thread.start()
        assert adoption_started.wait(timeout=5)
        assert not adoption_finished.is_set()
    finally:
        release_stale_prove.set()
        prove_thread.join(timeout=5)
        if adopt_thread.ident is not None:
            adopt_thread.join(timeout=5)

    assert not prove_thread.is_alive()
    assert not adopt_thread.is_alive()
    assert len(failures) == len(proofs) == 1
    assert isinstance(failures[0], InstanceStatePreflightError)
    assert "another host-global deployment lease is active" in str(failures[0])
    assert not adoptions
    proofs[0].require_valid(channel_id="prod")
    adopted_lease = json.loads(
        _deployment_lease_path(ownership).read_text(encoding="utf-8")
    )
    assert adopted_lease["phase"] == "proved"
    assert adopted_lease["nonce"] == first_lease["nonce"]

    monkeypatch.setattr(
        runtime_module,
        "_read_deployment_lease",
        original_read,
    )
    proof = _prove_empty_quiescence(
        channel="prod",
        host_global_root=ownership,
    )
    assert proof.nonce == first_lease["nonce"]


def test_deployment_producer_rejects_inventory_not_revalidated_after_quiescence(
    tmp_path,
) -> None:
    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_path = tmp_path / "missing-legacy.md"
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory_path = host_global_root / "legacy-owner-inventory.json"
    inventory_path.write_text(
        json.dumps(
            _legacy_owner_inventory_payload(
                [],
                writers_drained=False,
                validated_after_quiescence=False,
            )
        ),
        encoding="utf-8",
    )
    os.chmod(inventory_path, 0o600)

    with pytest.raises(InstanceStatePreflightError, match="complete drained"):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            legacy_path=legacy_path,
            inventory_path=inventory_path,
            backup_root=host_global_root / "backups" / "prod" / "latest",
            restore_root=None,
            quiescence_proof=_prove_empty_quiescence(
                channel="prod", host_global_root=host_global_root
            ),
        )

    assert _deployment_fence_path(host_global_root, "prod").is_file()
    assert not (host_global_root / "ownership-ledger.json").exists()
    assert not (host_global_root / "ownership-key.json").exists()


def test_finalizer_rejects_legacy_digest_only_owner_receipt_before_state_mutation(
    tmp_path,
) -> None:
    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_path = tmp_path / "missing-legacy.md"
    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    controller_token = _controller_token(controller_pid, env=env)
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        controller_pid=controller_pid,
        controller_start_token=controller_token,
    )
    inventory_helper, _ = _isolated_native_inventory_helper(tmp_path)
    result, quiescence_inventory = _run_quiescence_helper(
        tmp_path,
        controller_pid=controller_pid,
        controller_token=controller_token,
        env=env,
        inventory_helper=inventory_helper,
    )
    assert result.returncode == 0, result.stderr
    proof = _prove_instance_state_quiescence(
        channel="prod",
        host_global_root=host_global_root,
        inventory_path=quiescence_inventory,
    )
    owner_inventory = host_global_root / "legacy-owner-inventory.json"
    legacy_payload = _legacy_owner_inventory_payload([])
    legacy_payload.pop("source_evidence")
    owner_inventory.write_text(json.dumps(legacy_payload), encoding="utf-8")
    os.chmod(owner_inventory, 0o600)
    state_before = {
        path.relative_to(instance_state_root): path.read_bytes()
        for path in instance_state_root.rglob("*")
        if path.is_file()
    }

    with pytest.raises(InstanceStatePreflightError, match="complete drained"):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            legacy_path=legacy_path,
            inventory_path=owner_inventory,
            backup_root=host_global_root / "backups" / "prod" / "latest",
            restore_root=None,
            quiescence_proof=proof,
        )

    assert {
        path.relative_to(instance_state_root): path.read_bytes()
        for path in instance_state_root.rglob("*")
        if path.is_file() and path.name != "bootstrap.lock"
    } == state_before
    assert _deployment_fence_path(host_global_root, "prod").is_file()
    assert not (host_global_root / "ownership-ledger.json").exists()
    assert not (host_global_root / "ownership-key.json").exists()
    assert not (host_global_root / "ownership-key-rotation.json").exists()


def test_finalizer_rejects_caller_booleans_without_a_durable_quiescence_proof(tmp_path) -> None:
    """AC5/AC14: a caller assertion is never a production stop proof."""

    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="dev",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory = ownership / "legacy-owner-inventory.json"
    inventory.write_text(
        json.dumps(_legacy_owner_inventory_payload([])),
        encoding="utf-8",
    )
    os.chmod(inventory, 0o600)

    with pytest.raises(InstanceStatePreflightError, match="quiescence proof"):
        _finish_instance_state_deployment(
            channel="dev",
            instance_state_root=state,
            host_global_root=ownership,
            legacy_path=tmp_path / "legacy.md",
            inventory_path=inventory,
            backup_root=ownership / "backup",
            restore_root=None,
            quiescence_proof=None,
        )


def test_deployment_finish_recovers_interrupted_authority_cleanup(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "state", "prod"),
        tmp_path / "ownership",
    )
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, inventory = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=_current_registry_owners(runtime),
    )
    original_unlink = Path.unlink
    interrupted = False

    def interrupt_lease_unlink(path, *args, **kwargs):
        nonlocal interrupted
        if (
            path.name == "deployment-host-global-lease.json"
            and not interrupted
        ):
            interrupted = True
            raise OSError("injected cleanup interruption")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupt_lease_unlink)
    with pytest.raises(OSError, match="injected cleanup"):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=runtime.layout.root.parent,
            host_global_root=runtime.ledger.root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=inventory,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )
    assert not (
        runtime.ledger.root / "deployment-quiescence-proof.json"
    ).exists()
    assert _deployment_lease_path(runtime.ledger.root).is_file()
    monkeypatch.setattr(Path, "unlink", original_unlink)

    capsys.readouterr()
    assert runtime_module.main(
        [
            "deployment-finish",
            "--channel",
            "prod",
            "--instance-state-root",
            str(runtime.layout.root.parent),
            "--host-global-root",
            str(runtime.ledger.root),
            "--legacy-path",
            str(tmp_path / "missing-legacy.md"),
            "--inventory-path",
            str(inventory),
            "--backup-root",
            str(tmp_path / "backup"),
            "--quiescence-proof-path",
            str(runtime.ledger.root / "deployment-quiescence-proof.json"),
        ]
    ) == 0
    receipt = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1]
    )
    assert receipt["restart_fence_cleared"] is True
    assert not _deployment_lease_path(runtime.ledger.root).exists()
    assert not _deployment_fence_path(runtime.ledger.root, "prod").exists()


def test_deployment_finish_preserves_a_late_live_legacy_claim(
    tmp_path,
) -> None:
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "state", "prod"),
        tmp_path / "ownership",
    )
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, inventory = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=_current_registry_owners(runtime),
    )
    current_lease_bytes = _deployment_lease_path(
        runtime.ledger.root
    ).read_bytes()
    fence_path = _deployment_fence_path(runtime.ledger.root, "prod")
    fence_bytes = fence_path.read_bytes()
    legacy_lease = (
        runtime.ledger.root / "deployment-host-global-lease.json"
    )
    legacy_lease.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-lease.v2",
                "channel_id": "prod",
                "nonce": "late-live-v2",
                "phase": "claimed",
                "controller": {
                    "pid": os.getpid(),
                    "start_token": _controller_token(os.getpid()),
                },
            }
        ),
        encoding="utf-8",
    )
    legacy_lease.chmod(0o600)

    with pytest.raises(
        InstanceStatePreflightError,
        match="root deployment compatibility block does not match",
    ):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=runtime.layout.root.parent,
            host_global_root=runtime.ledger.root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=inventory,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )
    assert legacy_lease.is_file()
    assert (
        _deployment_lease_path(runtime.ledger.root).read_bytes()
        == current_lease_bytes
    )
    assert fence_path.read_bytes() == fence_bytes


def test_deployment_cleanup_keeps_the_v2_observable_block_until_terminal(
    tmp_path,
    monkeypatch,
) -> None:
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "state", "prod"),
        tmp_path / "ownership",
    )
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, inventory = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=_current_registry_owners(runtime),
    )
    compatibility_path = (
        runtime.ledger.root / "deployment-host-global-lease.json"
    )
    original_unlink = Path.unlink
    old_v2_begin_was_blocked = False

    def observed_terminal_unlink(path, *args, **kwargs):
        nonlocal old_v2_begin_was_blocked
        if path == compatibility_path:
            with pytest.raises(FileExistsError):
                runtime_module._write_private_json(
                    compatibility_path,
                    {
                        "schema": "agentic-pkm.host-deployment-lease.v2",
                        "channel_id": "prod",
                        "nonce": "late-v2",
                        "phase": "claimed",
                        "controller": {
                            "pid": os.getpid(),
                            "start_token": _controller_token(os.getpid()),
                        },
                    },
                )
            old_v2_begin_was_blocked = True
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", observed_terminal_unlink)
    receipt = _finish_instance_state_deployment(
        channel="prod",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        inventory_path=inventory,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    assert receipt["restart_fence_cleared"] is True
    assert old_v2_begin_was_blocked
    assert not compatibility_path.exists()
    assert not _deployment_lease_path(runtime.ledger.root).exists()


def test_restore_rejects_missing_durable_quiescence_proof_before_writes(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "ownership")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    _create_canonical_backup(
        runtime=runtime,
        backup_root=tmp_path / "backup",
        legacy_path=tmp_path / "missing-legacy.md",
    )
    before = {path.name: path.read_bytes() for path in layout.root.iterdir() if path.is_file()}

    with pytest.raises(InstanceStatePreflightError, match="quiescence proof"):
        InstanceStateBackup(layout, runtime.ledger).restore(
            tmp_path / "backup", quiescence_proof=None
        )

    assert {path.name: path.read_bytes() for path in layout.root.iterdir() if path.is_file()} == before


def test_host_wide_proof_rejects_live_or_racing_domains(tmp_path) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory = ownership / "legacy-owner-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "schema": "agentic-pkm.host-deployment-quiescence.v1",
                "inventory_complete": True,
                "probe_count": 2,
                "all_consumers_stopped": True,
                "domains": {"dev": [], "test": ["pkm-test-api"], "prod": [], "native": []},
                "owners": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(InstanceStatePreflightError, match="two-pass host-wide"):
        _prove_instance_state_quiescence(
            channel="prod", host_global_root=ownership, inventory_path=inventory
        )


def test_real_deployment_wrapper_probes_all_domains_twice_before_proof() -> None:
    producer = (Path(__file__).resolve().parents[2] / "scripts/lib/instance_state_deployment.sh").read_text(
        encoding="utf-8"
    )
    assert "instance_state_writer_inventory.py" in producer
    assert "prove-quiescent" in producer
    assert "pgrep" not in producer
    # Inspect the actual producer calls, not the earlier native facade's
    # command whitelist containing the same command names.
    producer = producer.split("prepare_instance_state_deployment() {", 1)[1]
    assert producer.index('stop "${mvr05_stop_service_args[@]}"') < producer.index(
        "deployment-prove"
    )
    assert producer.index("deployment-prove") < producer.index("deployment-finish")


def test_root_deploy_handoffs_runtime_owned_fence_and_floor_receipts(
    tmp_path,
    request: pytest.FixtureRequest,
) -> None:
    """A fresh rollout derives owners before init, lease, fence, or writer stop."""

    test_root = runtime_reachable_test_root(tmp_path, request)
    actual_root = os.geteuid() == 0
    runtime_uid = 65534 if actual_root else os.getuid()
    runtime_gid = 65534 if actual_root else os.getgid()
    event_log = test_root / "events.log"
    fake_bin = test_root / "bin"
    fake_bin.mkdir()
    runtime_reader = test_root / "read-runtime-receipt.py"
    runtime_reader.write_text(
        "import os, subprocess, sys\n"
        "path, event_log = sys.argv[1:]\n"
        "read = subprocess.run(\n"
        "    [sys.executable, '-c', 'from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())', path],\n"
        "    user=int(os.environ['LOCAL_UID']), group=int(os.environ['LOCAL_GID']),\n"
        "    extra_groups=[], capture_output=True, text=True, check=False,\n"
        ")\n"
        "if read.returncode != 0 or not read.stdout.strip():\n"
        "    sys.stderr.write(read.stderr)\n"
        "    raise SystemExit(read.returncode or 1)\n"
        "with open(event_log, 'a', encoding='utf-8') as output:\n"
        "    output.write('fence-plan-readable-as-runtime\\n')\n",
        encoding="utf-8",
    )
    python = fake_bin / "python3"
    python.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = - ]; then exec "$REAL_PYTHON" "$@"; fi\n'
        'printf \'python:%s\\n\' "$*" >> "$EVENT_LOG"\n'
        'case " $* " in\n'
        "  *' produce-legacy-owners '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{"writers_drained":false}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' redact-compose-fence-config '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' controller-token '*) printf 'linux:%064d\\n' 0; exit 0 ;;\n"
        "  *' compose-fence-plan '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --receipt-output ]; then printf \'{"schema":"fixture"}\\n\' > "$2"; chmod 0600 "$2"; break; fi\n'
        "      shift\n"
        "    done\n"
        "    printf 'api worker watcher heimdal-capture-watch\\n'; exit 0 ;;\n"
        "  *' prove-quiescent '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' validate-legacy-owners '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{"writers_drained":true}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *settings-rebind-runtime-floor-*)\n"
        "    printf '{\"schema\":\"fixture\"}\\n' > \"$2\"; chmod 0600 \"$2\"; exit 0 ;;\n"
        "esac\n"
        'exec "$REAL_PYTHON" "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    harness = test_root / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() {\n"
        "  printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"\n"
        '  case " $* " in\n'
        '    *" mvr05-record-floor "*)\n'
        '      for plan in "$INSTANCE_OWNERSHIP_HOST_STATE_DIR"/mvr05-fence-plan-*.json; do\n'
        '        [ -f "$plan" ] || continue\n'
        '        "$REAL_PYTHON" -c \'import os,stat,sys; s=os.stat(sys.argv[1]); print(f"fence-plan-owner:{s.st_uid}:{s.st_gid}:{stat.S_IMODE(s.st_mode):04o}")\' "$plan" >> "$EVENT_LOG"\n'
        '        if [ "${CHECK_RUNTIME_RECEIPTS:-0}" = "1" ]; then "$REAL_PYTHON" "$RUNTIME_RECEIPT_READER" "$plan" "$EVENT_LOG"; fi\n'
        '      done ;;\n'
        '  esac\n'
        f"  if [ \"${{1:-}}\" = config ]; then cat '{REPO_ROOT / 'docker-compose.yaml'}'; fi\n"
        "  return 0\n"
        "}\n"
        "prepare_instance_state_deployment fake_compose prod\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    ownership_root = test_root / "instance-ownership"
    ownership_root.mkdir(mode=0o700)
    if actual_root:
        os.chown(ownership_root, runtime_uid, runtime_gid)
    result = subprocess.run(
        ["bash", str(harness)],
        env={
            **os.environ,
            "EVENT_LOG": str(event_log),
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "REAL_PYTHON": sys.executable,
            "PYTHON": "python3",
            "LOCAL_UID": str(runtime_uid),
            "LOCAL_GID": str(runtime_gid),
            "CHECK_RUNTIME_RECEIPTS": "1" if actual_root else "0",
            "RUNTIME_RECEIPT_READER": str(runtime_reader),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    events = event_log.read_text(encoding="utf-8").splitlines()
    assert f"fence-plan-owner:{runtime_uid}:{runtime_gid}:0600" in events
    if actual_root:
        assert "fence-plan-readable-as-runtime" in events
    floor_receipt = ownership_root / "settings-rebind-runtime-floor-prod.json"
    floor_metadata = floor_receipt.stat()
    assert floor_metadata.st_uid == runtime_uid
    assert floor_metadata.st_gid == runtime_gid
    assert floor_metadata.st_mode & 0o777 == 0o600
    assert json.loads(floor_receipt.read_text(encoding="utf-8"))["phase"] == "installed"
    if actual_root:
        runtime_read = subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())",
                str(floor_receipt),
            ],
            user=runtime_uid,
            group=runtime_gid,
            extra_groups=[],
            capture_output=True,
            text=True,
            check=False,
        )
        assert runtime_read.returncode == 0, runtime_read.stderr
        assert '"phase":"installed"' in runtime_read.stdout
    assert "produce-legacy-owners" in events[0]
    assert "instance-state-init" in events[1]
    produce_index = next(i for i, event in enumerate(events) if "produce-legacy-owners" in event)
    begin_index = next(i for i, event in enumerate(events) if "deployment-begin" in event)
    stop_index = next(i for i, event in enumerate(events) if event.startswith("compose:stop "))
    proof_index = next(i for i, event in enumerate(events) if "deployment-prove" in event)
    validate_index = next(i for i, event in enumerate(events) if "validate-legacy-owners" in event)
    finish_index = next(i for i, event in enumerate(events) if "deployment-finish" in event)
    assert produce_index < begin_index < stop_index < proof_index < validate_index < finish_index


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to inject runtime handoff failure")
def test_root_ledger_handoff_failure_stops_before_writer_stop_or_floor(
    tmp_path,
    request: pytest.FixtureRequest,
) -> None:
    test_root = runtime_reachable_test_root(tmp_path, request)
    runtime_uid = 65534
    runtime_gid = 65534
    ownership_root = test_root / "ownership"
    ownership_root.mkdir(mode=0o700)
    vault = test_root / "vault"
    vault.mkdir()

    from app.instance.ownership_ledger import LegacyOwner, OwnershipLedger
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    identity = writer_inventory._owner_identity_material(
        vault, domain="dev", source="docker_env"
    )
    ledger = OwnershipLedger(ownership_root)
    ledger.bootstrap_legacy_owners(
        [LegacyOwner("dev", "binding-handoff", vault, *identity)],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    before = {
        path.name: path.read_bytes()
        for path in ownership_root.iterdir()
        if path.is_file()
    }

    fake_bin = test_root / "bin"
    fake_bin.mkdir()
    python = fake_bin / "python3"
    python.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from pathlib import Path\n"
        "from scripts import instance_state_writer_inventory as writer\n"
        "arguments = sys.argv[1:]\n"
        "if len(arguments) > 1 and Path(arguments[0]).name == 'instance_state_writer_inventory.py' and arguments[1] == 'produce-legacy-owners':\n"
        "    writer._docker_legacy_owner_sources = lambda: ([], ['docker:empty'])\n"
        "    writer._config_legacy_owner_sources = lambda repo_root, *, active_channel: ([], ['config:empty'])\n"
        "    real_run = writer.subprocess.run\n"
        "    def fail_runtime_handoff(command, *args, **kwargs):\n"
        "        if command and str(command[-1]) == '_ownership-ledger-runtime':\n"
        "            raise PermissionError('injected runtime handoff failure')\n"
        "        return real_run(command, *args, **kwargs)\n"
        "    writer.subprocess.run = fail_runtime_handoff\n"
        "    raise SystemExit(writer.main(arguments[1:]))\n"
        "os.execv(os.environ['REAL_PYTHON'], [os.environ['REAL_PYTHON'], *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    harness = test_root / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() { printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"; }\n"
        "prepare_instance_state_deployment fake_compose prod\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    event_log = test_root / "events.log"
    result = subprocess.run(
        ["bash", str(harness)],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "REAL_PYTHON": sys.executable,
            "PYTHON": "python3",
            "EVENT_LOG": str(event_log),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "LOCAL_UID": str(runtime_uid),
            "LOCAL_GID": str(runtime_gid),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "ownership ledger runtime identity could not be entered" in result.stderr
    assert not event_log.exists()
    assert not (ownership_root / "settings-rebind-runtime-floor-prod.json").exists()
    after = {
        path.name: path.read_bytes()
        for path in ownership_root.iterdir()
        if path.is_file()
    }
    assert after == before


@pytest.mark.parametrize(
    "legacy_path",
    (
        "/Users/operator/agentic-pkm/app-local.md",
        "/Volumes/legacy/agentic-pkm/app-local.md",
        "/app/tmp/../tmp/agentic-pkm/app-local.md",
        "/app/tmp/agentic-pkm/legacy/app-local.md",
        "/app/tmp/legacy-link/app-local.md",
    ),
)
def test_real_deployment_wrapper_rejects_host_legacy_settings_before_init(
    tmp_path: Path, legacy_path: str
) -> None:
    """A host-side legacy override cannot be mistaken for an absent source."""

    event_log = tmp_path / "events.log"
    harness = tmp_path / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() { printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"; }\n"
        "prepare_instance_state_deployment fake_compose prod\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    ownership_root = tmp_path / "instance-ownership"
    ownership_root.mkdir(mode=0o700)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DESIGN_HANDOFF_APP_LOCAL_SETTINGS", "MVR03_PRINCIPAL_CUTOVER"}
    }
    env.update(
        {
            "DESIGN_HANDOFF_APP_LOCAL_SETTINGS": legacy_path,
            "EVENT_LOG": str(event_log),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "MVR03_PRINCIPAL_CUTOVER": "0",
        }
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 78, result.stderr
    assert "configured DESIGN_HANDOFF_APP_LOCAL_SETTINGS" in result.stderr
    assert "refusing before initialization" in result.stderr
    assert not event_log.exists()
    assert not any(ownership_root.iterdir())


def test_real_deployment_wrapper_reads_channel_legacy_settings_before_init(
    tmp_path: Path,
) -> None:
    """A configured channel-file override is guarded before the producer runs."""

    event_log = tmp_path / "events.log"
    channel_env = tmp_path / "prod.env"
    host_path = "/Users/operator/agentic-pkm/app-local.md"
    channel_env.write_text(
        "APP_IMAGE_TAG=fixture\n"
        f"  export DESIGN_HANDOFF_APP_LOCAL_SETTINGS = {host_path}\n",
        encoding="utf-8",
    )
    harness = tmp_path / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() { printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"; }\n"
        f"prepare_instance_state_deployment fake_compose prod '{channel_env}'\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    ownership_root = tmp_path / "instance-ownership"
    ownership_root.mkdir(mode=0o700)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DESIGN_HANDOFF_APP_LOCAL_SETTINGS", "MVR03_PRINCIPAL_CUTOVER"}
    }
    env.update(
        {
            "EVENT_LOG": str(event_log),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "MVR03_PRINCIPAL_CUTOVER": "0",
        }
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 78, result.stderr
    assert "configured DESIGN_HANDOFF_APP_LOCAL_SETTINGS" in result.stderr
    assert host_path not in result.stderr
    assert not event_log.exists()
    assert not any(ownership_root.iterdir())


def test_effective_legacy_path_distinguishes_empty_shell_value_from_unset(
    tmp_path: Path,
) -> None:
    """Compose's empty shell override selects the canonical default path."""

    channel_env = tmp_path / "prod.env"
    channel_env.write_text(
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/Users/operator/app-local.md\n",
        encoding="utf-8",
    )
    harness = tmp_path / "read-effective-path.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "_instance_state_deployment_effective_legacy_path prod \"$1\"\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key != "DESIGN_HANDOFF_APP_LOCAL_SETTINGS"
    }

    unset_result = subprocess.run(
        ["bash", str(harness), str(channel_env)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    empty_env = {**base_env, "DESIGN_HANDOFF_APP_LOCAL_SETTINGS": ""}
    empty_result = subprocess.run(
        ["bash", str(harness), str(channel_env)],
        env=empty_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert unset_result.returncode == 0, unset_result.stderr
    assert empty_result.returncode == 0, empty_result.stderr
    assert unset_result.stdout.strip() == "/Users/operator/app-local.md"
    assert empty_result.stdout.strip() == "/app/tmp/agentic-pkm/app-local.md"


def test_real_deployment_wrapper_rejects_duplicate_channel_legacy_settings(
    tmp_path: Path,
) -> None:
    """A first safe declaration cannot mask a later unsafe effective value."""

    event_log = tmp_path / "events.log"
    channel_env = tmp_path / "prod.env"
    host_path = "/Volumes/legacy/agentic-pkm/app-local.md"
    channel_env.write_text(
        "  DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp/agentic-pkm/app-local.md\n"
        f"\t export DESIGN_HANDOFF_APP_LOCAL_SETTINGS = {host_path}\n",
        encoding="utf-8",
    )
    harness = tmp_path / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() { printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"; }\n"
        f"prepare_instance_state_deployment fake_compose prod '{channel_env}'\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    ownership_root = tmp_path / "instance-ownership"
    ownership_root.mkdir(mode=0o700)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DESIGN_HANDOFF_APP_LOCAL_SETTINGS", "MVR03_PRINCIPAL_CUTOVER"}
    }
    env.update(
        {
            "EVENT_LOG": str(event_log),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "MVR03_PRINCIPAL_CUTOVER": "0",
        }
    )
    result = subprocess.run(
        ["bash", str(harness)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 78, result.stderr
    assert "duplicate DESIGN_HANDOFF_APP_LOCAL_SETTINGS" in result.stderr
    assert host_path not in result.stderr
    assert not event_log.exists()
    assert not any(ownership_root.iterdir())


def test_real_deployment_wrapper_mounts_selected_root_at_cutover_alias(
    tmp_path,
) -> None:
    """Cutover receives exactly the selected root even outside full-host mounts."""

    event_log = tmp_path / "events.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    python = fake_bin / "python3"
    python.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = - ]; then exec "$REAL_PYTHON" "$@"; fi\n'
        'printf \'python:%s\\n\' "$*" >> "$EVENT_LOG"\n'
        'case " $* " in\n'
        "  *' produce-legacy-owners '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{"writers_drained":false}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' redact-compose-fence-config '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' controller-token '*) printf 'linux:%064d\\n' 0; exit 0 ;;\n"
        "  *' compose-fence-plan '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --receipt-output ]; then printf \'{"schema":"fixture"}\\n\' > "$2"; chmod 0600 "$2"; break; fi\n'
        "      shift\n"
        "    done\n"
        "    printf 'api worker watcher heimdal-capture-watch\\n'; exit 0 ;;\n"
        "  *' prove-quiescent '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "  *' validate-legacy-owners '*)\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '      if [ "$1" = --output ]; then printf \'{"writers_drained":true}\\n\' > "$2"; exit 0; fi\n'
        "      shift\n"
        "    done\n"
        "    exit 2 ;;\n"
        "esac\n"
        'exec "$REAL_PYTHON" "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    harness = tmp_path / "run-wrapper.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"source '{REPO_ROOT / 'scripts/lib/instance_state_deployment.sh'}'\n"
        "fake_compose() {\n"
        "  printf 'compose:%s\\n' \"$*\" >> \"$EVENT_LOG\"\n"
        f"  if [ \"${{1:-}}\" = config ]; then cat '{REPO_ROOT / 'docker-compose.yaml'}'; fi\n"
        "  return 0\n"
        "}\n"
        "prepare_instance_state_deployment fake_compose prod\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    selected_root = "/srv/operator/vault"
    ownership_root = tmp_path / "instance-ownership"
    ownership_root.mkdir(mode=0o700)
    result = subprocess.run(
        ["bash", str(harness)],
        env={
            **os.environ,
            "EVENT_LOG": str(event_log),
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "MVR01C_ROLLBACK_VAULT_BINDING_ID": "binding-selected",
            "MVR01C_ROLLBACK_VAULT_ROOT": selected_root,
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "REAL_PYTHON": sys.executable,
            "PYTHON": "python3",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    cutover = next(
        event
        for event in event_log.read_text(encoding="utf-8").splitlines()
        if "authority-cutover" in event
    )
    assert f"--volume {selected_root}:/app/selected-vault:ro" in cutover
    assert "--rollback-vault-binding-id binding-selected" in cutover
    assert "--selected-root /app/selected-vault" in cutover
    assert "--native-launcher /app/scripts/scalar_rollback_native.sh" in cutover


def _legacy_owner_source_fixture(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    repo_root = tmp_path / "repo"
    (repo_root / "config" / "deploy").mkdir(parents=True)
    roots: dict[str, Path] = {}
    for channel in ("dev", "test", "prod", "native"):
        root = tmp_path / f"vault-{channel}"
        root.mkdir()
        roots[channel] = root
        (repo_root / f".env.{channel}.local").write_text(
            f"VAULT_ROOT={root}\nWATCHER_VAULT_PATH={root}\n",
            encoding="utf-8",
        )
    return repo_root, roots


def test_legacy_owner_producer_derives_all_domains_without_preseeded_inventory(
    tmp_path,
) -> None:
    repo_root, roots = _legacy_owner_source_fixture(tmp_path)
    exported_dev_root = tmp_path / "vault-dev-exported"
    exported_dev_root.mkdir()
    native_scalar_root = tmp_path / "vault-native-scalar"
    native_scalar_root.mkdir()
    blocked_xdg = tmp_path / "blocked-xdg"
    blocked_xdg.write_text("not a directory\n", encoding="utf-8")
    native_home = tmp_path / "home"
    native_store = (
        native_home / "Library" / "Application Support" / "Agentic PKM" / "app-local.md"
    )
    native_store.parent.mkdir(parents=True)
    native_store.write_text(
        "---\n"
        "schema: agentic-pkm.app-local.v1\n"
        "knownVaults:\n"
        "  native-scalar:\n"
        f"    path: {native_scalar_root}\n"
        "---\n",
        encoding="utf-8",
    )
    inventory = tmp_path / "legacy-owner-inventory.json"
    env = {
        **os.environ,
        "PATH": _empty_docker_path(tmp_path),
        "HOME": str(native_home),
        "XDG_DATA_HOME": str(blocked_xdg / "child"),
        # A governed caller may export bindings for more than the channel it is
        # deploying. Non-active bindings are owner sources too and cannot be
        # silently omitted from the host-wide baseline.
        "VAULT_ROOT_DEV": str(exported_dev_root),
    }

    produced = subprocess.run(
        [
            sys.executable,
            str(WRITER_INVENTORY_HELPER),
            "produce-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "prod",
            "--output",
            str(inventory),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert produced.returncode == 0, produced.stderr
    payload = json.loads(inventory.read_text(encoding="utf-8"))
    assert payload["inventory_complete"] is True
    assert payload["writers_drained"] is False
    assert payload["owners"] == [
        {"channel_id": "dev", "root": str(roots["dev"].resolve())},
        {"channel_id": "dev", "root": str(exported_dev_root.resolve())},
        {"channel_id": "native", "root": str(roots["native"].resolve())},
        {"channel_id": "native", "root": str(native_scalar_root.resolve())},
        {"channel_id": "prod", "root": str(roots["prod"].resolve())},
        {"channel_id": "test", "root": str(roots["test"].resolve())},
    ]
    assert payload["source_evidence"]["owners"] == payload["owners"]
    assert payload["source_digest"] == hashlib.sha256(
        json.dumps(
            payload["source_evidence"], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    validated = subprocess.run(
        [
            sys.executable,
            str(WRITER_INVENTORY_HELPER),
            "validate-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "prod",
            "--inventory",
            str(inventory),
            "--output",
            str(inventory),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validated.returncode == 0, validated.stderr
    validated_payload = json.loads(inventory.read_text(encoding="utf-8"))
    assert validated_payload["writers_drained"] is True
    assert validated_payload["source_evidence"] == payload["source_evidence"]


def test_legacy_owner_producer_rejects_racing_config_source(tmp_path) -> None:
    repo_root, roots = _legacy_owner_source_fixture(tmp_path)
    inventory = tmp_path / "legacy-owner-inventory.json"
    ready_r, ready_w = os.pipe()
    continue_r, continue_w = os.pipe()
    env = {
        **os.environ,
        "PATH": _empty_docker_path(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "INSTANCE_STATE_OWNER_INVENTORY_TEST_BETWEEN_READY_FD": str(ready_w),
        "INSTANCE_STATE_OWNER_INVENTORY_TEST_BETWEEN_CONTINUE_FD": str(continue_r),
    }
    helper = subprocess.Popen(
        [
            sys.executable,
            str(WRITER_INVENTORY_HELPER),
            "produce-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "prod",
            "--output",
            str(inventory),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=(ready_w, continue_r),
        text=True,
    )
    os.close(ready_w)
    os.close(continue_r)
    try:
        assert os.read(ready_r, 1) == b"R"
        (repo_root / ".env.test.local").write_text(
            f"VAULT_ROOT={roots['test']}\n# raced\n", encoding="utf-8"
        )
        os.write(continue_w, b"C")
        _, stderr = helper.communicate(timeout=10)
    finally:
        os.close(ready_r)
        os.close(continue_w)
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=5)
    assert helper.returncode != 0
    assert stderr == "legacy owner sources are incomplete or racing\n"
    assert not inventory.exists()


def test_legacy_owner_validation_rejects_source_change_after_preflight(tmp_path) -> None:
    repo_root, roots = _legacy_owner_source_fixture(tmp_path)
    inventory = tmp_path / "legacy-owner-inventory.json"
    env = {
        **os.environ,
        "PATH": _empty_docker_path(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
    }
    command = [
        sys.executable,
        str(WRITER_INVENTORY_HELPER),
        "produce-legacy-owners",
        "--repo-root",
        str(repo_root),
        "--active-channel",
        "prod",
        "--output",
        str(inventory),
    ]
    produced = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    assert produced.returncode == 0, produced.stderr
    (repo_root / ".env.dev.local").write_text(
        f"VAULT_ROOT={roots['dev']}\n# changed after preflight\n", encoding="utf-8"
    )

    validated = subprocess.run(
        [
            *command[:2],
            "validate-legacy-owners",
            *command[3:-2],
            "--inventory",
            str(inventory),
            "--output",
            str(inventory),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert validated.returncode != 0
    assert validated.stderr == "legacy owner sources are incomplete or racing\n"
    assert json.loads(inventory.read_text(encoding="utf-8"))["writers_drained"] is False


def test_legacy_owner_validation_rejects_root_identity_change_after_preflight(tmp_path) -> None:
    repo_root, roots = _legacy_owner_source_fixture(tmp_path)
    inventory = tmp_path / "legacy-owner-inventory.json"
    env = {
        **os.environ,
        "PATH": _empty_docker_path(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
    }
    command = [
        sys.executable,
        str(WRITER_INVENTORY_HELPER),
        "produce-legacy-owners",
        "--repo-root",
        str(repo_root),
        "--active-channel",
        "prod",
        "--output",
        str(inventory),
    ]
    produced = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    assert produced.returncode == 0, produced.stderr
    replaced = tmp_path / "vault-test-replaced"
    roots["test"].rename(replaced)
    roots["test"].mkdir()

    validated = subprocess.run(
        [
            *command[:2],
            "validate-legacy-owners",
            *command[3:-2],
            "--inventory",
            str(inventory),
            "--output",
            str(inventory),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert validated.returncode != 0
    assert validated.stderr == "legacy owner sources are incomplete or racing\n"
    assert json.loads(inventory.read_text(encoding="utf-8"))["writers_drained"] is False


def test_legacy_owner_producer_rejects_missing_explicit_source_before_output(
    tmp_path,
) -> None:
    repo_root, _ = _legacy_owner_source_fixture(tmp_path)
    inventory = tmp_path / "legacy-owner-inventory.json"
    env = {
        **os.environ,
        "PATH": _empty_docker_path(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "INSTANCE_LEGACY_OWNER_CONFIG_PATHS": str(tmp_path / "missing.env"),
    }

    result = subprocess.run(
        [
            sys.executable,
            str(WRITER_INVENTORY_HELPER),
            "produce-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "prod",
            "--output",
            str(inventory),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert result.stderr == "required legacy owner config source is missing\n"
    assert not inventory.exists()


def test_legacy_owner_producer_reads_stopped_compose_config_and_scalar_store(
    tmp_path, monkeypatch
) -> None:
    mounted = tmp_path / "mounted-vault"
    selected = tmp_path / "selected-vault"
    mounted.mkdir()
    selected.mkdir()
    container_id = "a" * 64
    inspected = [
        {
            "Id": container_id,
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "pkm-test",
                    "com.docker.compose.service": "api",
                },
                "Env": [
                    "VAULT_ROOT=/app/vault",
                    "WATCHER_VAULT_PATH=/app/vault",
                    "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp-test/agentic-pkm/app-local.md",
                ],
            },
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(mounted),
                    "Destination": "/app/vault",
                },
                {
                    "Type": "bind",
                    "Source": str(tmp_path),
                    "Destination": "/Users/tester",
                },
            ],
        }
    ]

    def fake_checked(command, *, label, env=None):
        del label, env
        if command[:3] == ["docker", "ps", "-a"]:
            return f"{container_id}\n"
        if command[:2] == ["docker", "inspect"]:
            return json.dumps(inspected)
        raise AssertionError(command)

    app_local = (
        "---\n"
        "schema: agentic-pkm.app-local.v1\n"
        "knownVaults:\n"
        "  selected:\n"
        "    path: /Users/tester/selected-vault\n"
        "---\n"
        "# App Local Settings\n"
    ).encode()
    monkeypatch.setattr(writer_inventory, "_run_checked", fake_checked)
    monkeypatch.setattr(writer_inventory, "_docker_copy_file", lambda *_: app_local)

    owners, fingerprints = writer_inventory._docker_legacy_owner_sources()

    assert owners == [
        writer_inventory.LegacyOwnerRecord("test", str(mounted.resolve()), source="docker_env"),
        writer_inventory.LegacyOwnerRecord(
            "test", str(selected.resolve()), source="docker_app_local"
        ),
    ]
    assert len(fingerprints) == 1


def _shared_store_writer(container_id: str, service: str, mounts: list[dict]) -> dict:
    return {
        "Id": container_id,
        "Config": {
            "Labels": {
                "com.docker.compose.project": "pkm-prod",
                "com.docker.compose.service": service,
            },
            "Env": [],
        },
        "Mounts": mounts,
    }


_SHARED_ALIAS_STORE = (
    "---\n"
    "schema: design-handoff.app-local.v1\n"
    "lastActiveVaultRef: path:/app/vault\n"
    "knownVaults:\n"
    "  path:/app/vault:\n"
    "    path: /app/vault\n"
    "---\n"
    "# App Local Settings\n"
).encode()


def _patch_docker_inventory(monkeypatch, inspected: list[dict]) -> None:
    def fake_checked(command, *, label, env=None):
        del label, env
        if command[:3] == ["docker", "ps", "-a"]:
            return "".join(item["Id"] + "\n" for item in inspected)
        if command[:2] == ["docker", "inspect"]:
            return json.dumps(inspected)
        raise AssertionError(command)

    monkeypatch.setattr(writer_inventory, "_run_checked", fake_checked)
    monkeypatch.setattr(writer_inventory, "_docker_copy_file", lambda *_: _SHARED_ALIAS_STORE)


@pytest.mark.parametrize("mount_type", ["volume", "bind"])
@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_owner_producer_accepts_shared_store_alias_mounted_by_another_writer(
    tmp_path, monkeypatch, reverse, mount_type
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    identity = {"Type": "bind", "Source": str(vault), "Destination": str(vault)}
    alias = {"Type": "bind", "Source": str(vault), "Destination": "/app/vault"}
    # PROD (#6964): only api mounts the alias, but both read the same runtime volume.
    store = {"Type": mount_type, "Source": "/vol/runtime", "Destination": "/app/tmp"}
    writers = [
        _shared_store_writer("a" * 64, "api", [identity, alias, store]),
        _shared_store_writer("b" * 64, "watcher", [store, identity]),
    ]
    _patch_docker_inventory(monkeypatch, writers[::-1] if reverse else writers)

    owners, _fingerprints = writer_inventory._docker_legacy_owner_sources()

    assert owners == [
        writer_inventory.LegacyOwnerRecord("prod", str(vault.resolve()), source="docker_app_local")
    ]


@pytest.mark.parametrize("backing", ["different", "unmounted", "nested", "tmpfs", "different_file"])
def test_legacy_owner_producer_refuses_alias_from_separate_store(
    tmp_path, monkeypatch, backing
) -> None:
    alias = {"Type": "bind", "Source": str(tmp_path), "Destination": "/app/vault"}
    store = {"Type": "volume", "Source": "/vol/store-a", "Destination": "/app/tmp"}
    watcher = _shared_store_writer("b" * 64, "watcher", [store])
    if backing == "different":
        watcher["Mounts"] = [dict(store, Source="/vol/store-b")]
    elif backing == "unmounted":
        watcher["Mounts"] = []
    elif backing in ("nested", "tmpfs"):
        override = {"Type": "tmpfs"} if backing == "tmpfs" else dict(store, Source="/vol/store-b")
        watcher["Mounts"].append(dict(override, Destination="/app/tmp/agentic-pkm"))
    else:
        watcher["Config"]["Env"] = [
            "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp/other/app-local.md"
        ]
    _patch_docker_inventory(monkeypatch, [
        _shared_store_writer("a" * 64, "api", [store, alias]),
        watcher,
    ])

    with pytest.raises(writer_inventory.InventoryError, match="legacy app-local owner root has no host mount"):
        writer_inventory._docker_legacy_owner_sources()


def test_legacy_owner_producer_refuses_store_alias_no_writer_mounts(tmp_path, monkeypatch) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    identity = {"Type": "bind", "Source": str(vault), "Destination": str(vault)}
    _patch_docker_inventory(monkeypatch, [
        _shared_store_writer("a" * 64, "api", [identity]),
        _shared_store_writer("b" * 64, "watcher", [identity]),
    ])

    with pytest.raises(writer_inventory.InventoryError, match="legacy app-local owner root has no host mount"):
        writer_inventory._docker_legacy_owner_sources()


def test_legacy_owner_producer_parses_canonical_quoted_app_local_paths() -> None:
    raw = (
        "---\n"
        "schema: agentic-pkm.app-local.v1\n"
        "knownVaults:\n"
        "  path:/private/example:\n"
        "    path: '/Users/operator/Vault #1'\n"
        "  quote-ref:\n"
        '    path: "/Users/operator/Vault \\u2603"\n'
        "---\n"
    ).encode()

    assert writer_inventory._parse_app_local_roots(
        raw, domain="test", source="config_app_local"
    ) == [
        "/Users/operator/Vault #1",
        "/Users/operator/Vault ☃",
    ]


def test_foreground_controller_inventory_helper_passes_without_self_observation(tmp_path) -> None:
    inventory_helper, _ = _isolated_native_inventory_helper(tmp_path)
    path = _empty_docker_path(tmp_path)
    controller = tmp_path / "deploy_channel.sh"
    output = tmp_path / "inventory.json"
    controller.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        'token="$(\"$PYTHON\" \"$HELPER\" controller-token --pid \"$$\")"\n'
        '"$PYTHON" "$HELPER" prove-quiescent --controller-pid "$$" '
        '--controller-start-token "$token" --output "$OUTPUT"\n',
        encoding="utf-8",
    )
    controller.chmod(0o755)
    result = subprocess.run(
        [str(controller)],
        env={
            **os.environ,
            "PATH": path,
            "PYTHON": sys.executable,
            "HELPER": str(inventory_helper),
            "OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema"] == "agentic-pkm.host-deployment-quiescence.v2"
    assert payload["probe_count"] == 2
    assert payload["domains"] == {"dev": [], "native": [], "prod": [], "test": []}
    assert len(payload["snapshot_digests"]) == 2
    assert payload["snapshot_digests"][0] == payload["snapshot_digests"][1]


def test_actual_native_launcher_in_foreign_process_group_blocks(tmp_path) -> None:
    """A launcher started in its own session (a foreign process group) must
    still be detected as a live native writer.

    This is the case the guard exists to catch: a genuinely concurrent,
    unrelated deployment that does not share the controller's process tree.
    """

    inventory_helper, pids_path = _isolated_native_inventory_helper(tmp_path)
    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    token = _controller_token(controller_pid, env=env)
    launcher = _start_blocking_launcher(
        _write_blocking_launcher(tmp_path), separate_session=True
    )
    pids_path.write_text(json.dumps([launcher.pid]), encoding="utf-8")
    try:
        result, output = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=token,
            env=env,
            inventory_helper=inventory_helper,
        )
    finally:
        _stop_blocking_launcher(launcher)
    assert result.returncode != 0
    assert result.stderr == "host-wide writer inventory is live or racing\n"
    assert not output.exists()


def test_actual_native_launcher_in_controllers_process_group_is_not_a_writer(
    tmp_path,
) -> None:
    """A launcher started inside the controller's own process group -- the
    shape of a deploy script's own forked subshell -- must not be reported as
    a native writer (Issue #4538).
    """

    inventory_helper, pids_path = _isolated_native_inventory_helper(tmp_path)
    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    token = _controller_token(controller_pid, env=env)
    launcher = _start_blocking_launcher(
        _write_blocking_launcher(tmp_path), separate_session=False
    )
    pids_path.write_text(json.dumps([launcher.pid]), encoding="utf-8")
    try:
        result, output = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=token,
            env=env,
            inventory_helper=inventory_helper,
        )
    finally:
        _stop_blocking_launcher(launcher)
    assert result.returncode == 0, result.stderr
    assert output.exists()


def test_actual_launcher_appearing_between_real_probes_blocks_without_sleep(tmp_path) -> None:
    inventory_helper, pids_path = _isolated_native_inventory_helper(tmp_path)
    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    token = _controller_token(controller_pid, env=env)
    output = tmp_path / "inventory.json"
    ready_r, ready_w = os.pipe()
    continue_r, continue_w = os.pipe()
    helper_env = {
        **env,
        "INSTANCE_STATE_INVENTORY_TEST_BETWEEN_READY_FD": str(ready_w),
        "INSTANCE_STATE_INVENTORY_TEST_BETWEEN_CONTINUE_FD": str(continue_r),
    }
    helper = subprocess.Popen(
        [
            sys.executable,
            str(inventory_helper),
            "prove-quiescent",
            "--controller-pid",
            str(controller_pid),
            "--controller-start-token",
            token,
            "--output",
            str(output),
        ],
        env=helper_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=(ready_w, continue_r),
        text=True,
    )
    os.close(ready_w)
    os.close(continue_r)
    launcher: subprocess.Popen[bytes] | None = None
    try:
        assert os.read(ready_r, 1) == b"R"
        launcher = _start_blocking_launcher(
            _write_blocking_launcher(tmp_path), separate_session=True
        )
        pids_path.write_text(json.dumps([launcher.pid]), encoding="utf-8")
        os.write(continue_w, b"C")
        _, stderr = helper.communicate(timeout=10)
    finally:
        os.close(ready_r)
        os.close(continue_w)
        if launcher is not None:
            _stop_blocking_launcher(launcher)
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=5)
    assert helper.returncode != 0
    assert stderr == "host-wide writer inventory is live or racing\n"
    assert not output.exists()


def test_isolated_native_inventory_preserves_foreign_writer_detection(tmp_path) -> None:
    """An unrelated writer cannot contaminate the census; declaring it must refuse proof."""
    inventory_helper, pids_path = _isolated_native_inventory_helper(tmp_path)
    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    token = _controller_token(controller_pid, env=env)
    launcher = _start_blocking_launcher(
        _write_blocking_launcher(tmp_path), separate_session=True
    )
    try:
        result, output = _run_quiescence_helper(
            tmp_path, controller_pid=controller_pid, controller_token=token,
            env=env, inventory_helper=inventory_helper,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(output.read_text(encoding="utf-8"))
        assert payload["probe_count"] == 2
        assert payload["domains"]["native"] == []
        output.unlink()
        pids_path.write_text(json.dumps([launcher.pid]), encoding="utf-8")
        result, output = _run_quiescence_helper(
            tmp_path, controller_pid=controller_pid, controller_token=token,
            env=env, inventory_helper=inventory_helper,
        )
        assert result.returncode != 0
        assert result.stderr == "host-wide writer inventory is live or racing\n"
        assert not output.exists()
    finally:
        _stop_blocking_launcher(launcher)


def test_docker_enumeration_error_fails_closed_without_proof(tmp_path) -> None:
    fake_bin = tmp_path / "docker-bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/usr/bin/env bash\nexit 71\n", encoding="utf-8")
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    controller_pid = os.getpid()
    result, output = _run_quiescence_helper(
        tmp_path,
        controller_pid=controller_pid,
        controller_token=_controller_token(controller_pid, env=env),
        env=env,
    )
    assert result.returncode != 0
    assert "docker process enumeration failed" in result.stderr
    assert not output.exists()


def test_native_process_enumeration_error_fails_closed_without_proof(tmp_path) -> None:
    controller_pid = os.getpid()
    controller_token = _controller_token(controller_pid)
    output = tmp_path / "inventory.json"
    if sys.platform.startswith("linux"):
        env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
        result, _ = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=controller_token,
            env=env,
            inventory_helper=_persistent_native_error_inventory_helper(tmp_path),
        )
        stderr = result.stderr
        helper = None
    else:
        fake_bin = tmp_path / "native-bin"
        fake_bin.mkdir()
        docker = fake_bin / "docker"
        docker.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        docker.chmod(0o755)
        ps = fake_bin / "ps"
        ps.write_text(
            "#!/usr/bin/env bash\n"
            "case \" $* \" in\n"
            "  *\" -p \"*) exec /bin/ps \"$@\" ;;\n"
            "  *) exit 72 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        ps.chmod(0o755)
        result, _ = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=controller_token,
            env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
        )
        helper = None
        stderr = result.stderr
    assert (helper.returncode if helper is not None else result.returncode) != 0
    assert "native process enumeration failed" in stderr
    assert not output.exists()


def _install_fake_linux_proc_listing(
    monkeypatch, pids: list[int], *, pids_by_read: list[list[int]] | None = None
) -> list[int]:
    real_path = writer_inventory.Path
    proc_list_reads: list[int] = []

    class FakeProcDirectory:
        def iterdir(self):
            read_index = len(proc_list_reads)
            proc_list_reads.append(1)
            listed_pids = (
                pids_by_read[read_index]
                if pids_by_read is not None and read_index < len(pids_by_read)
                else pids
            )
            return [type("ProcEntry", (), {"name": str(pid)})() for pid in listed_pids]

    def path_factory(value, *parts):
        if str(value) == "/proc" and not parts:
            return FakeProcDirectory()
        return real_path(value, *parts)

    monkeypatch.setattr(writer_inventory, "Path", path_factory)
    return proc_list_reads


def test_prove_quiescent_retries_disappearing_linux_pid_with_complete_new_census(
    monkeypatch, tmp_path
) -> None:
    """A raced census is discarded before the shipped proof path retries it."""

    controller = writer_inventory.ProcessRecord(
        pid=900,
        ppid=1,
        pgid=900,
        start_token="linux:" + "a" * 64,
        argv=("deploy_channel.sh",),
    )
    proc_list_reads = _install_fake_linux_proc_listing(
        monkeypatch, [901], pids_by_read=[[901], [], []]
    )
    stat = _linux_stat_fixture(901)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[FileNotFoundError()] * 3 + [stat, stat, stat, stat],
        cmdlines=[b"/usr/bin/sleep\0", b"/usr/bin/sleep\0"],
        gone=True,
    )
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    monkeypatch.setattr(writer_inventory, "_record_for_pid", lambda *args, **kwargs: controller)
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    monkeypatch.setattr(writer_inventory, "controller_namespace_digest", lambda *args: "b" * 64)
    output = tmp_path / "inventory.json"

    assert (
        writer_inventory.main(
            [
                "prove-quiescent",
                "--controller-pid",
                str(controller.pid),
                "--controller-start-token",
                controller.start_token,
                "--output",
                str(output),
            ]
        )
        == 0
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["probe_count"] == 2
    assert payload["controller_namespace_digest"] == "b" * 64
    assert payload["domains"] == {"dev": [], "native": [], "prod": [], "test": []}
    assert payload["snapshot_digests"][0] == payload["snapshot_digests"][1]
    assert len(proc_list_reads) == 3


def test_prove_quiescent_waits_out_a_burst_of_exiting_processes(monkeypatch, tmp_path) -> None:
    """Processes exiting right after the writer stop delay the proof, not refuse it."""

    controller = writer_inventory.ProcessRecord(
        pid=900,
        ppid=1,
        pgid=900,
        start_token="linux:" + "a" * 64,
        argv=("deploy_channel.sh",),
    )
    spoiled = 6
    proc_list_reads = _install_fake_linux_proc_listing(
        monkeypatch, [], pids_by_read=[[901 + index] for index in range(spoiled)]
    )

    def exiting_process(pid, boot_id, *, fail_closed_on_gone=False):
        del pid, boot_id, fail_closed_on_gone
        raise writer_inventory._LinuxCensusIncomplete("native process enumeration failed")

    pauses: list[float] = []
    monkeypatch.setattr(writer_inventory.time, "sleep", pauses.append)
    monkeypatch.setattr(writer_inventory, "_linux_record", exiting_process)
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    monkeypatch.setattr(writer_inventory, "_record_for_pid", lambda *args, **kwargs: controller)
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    monkeypatch.setattr(writer_inventory, "controller_namespace_digest", lambda *args: "b" * 64)
    output = tmp_path / "inventory.json"

    writer_inventory.prove_quiescent(
        controller_pid=controller.pid,
        controller_start_token=controller.start_token,
        output=output,
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["domains"] == {"dev": [], "native": [], "prod": [], "test": []}
    assert pauses == [writer_inventory.LINUX_CENSUS_RETRY_SECONDS] * spoiled
    # Six spoiled lists, then one complete list for each of the two snapshots.
    assert len(proc_list_reads) == spoiled + 2


def test_prove_quiescent_cli_refuses_controller_loss_after_census_retry(
    monkeypatch, tmp_path
) -> None:
    """A retried census cannot prove quiescence after its controller disappears."""

    controller = writer_inventory.ProcessRecord(
        pid=900,
        ppid=1,
        pgid=900,
        start_token="linux:" + "a" * 64,
        argv=("deploy_channel.sh",),
    )
    proc_list_reads = _install_fake_linux_proc_listing(
        monkeypatch, [], pids_by_read=[[], [900], []]
    )
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[FileNotFoundError()] * 3,
        cmdlines=[],
        gone=True,
    )
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    controller_reads: list[int] = []

    def controller_record(pid, *, linux_boot_id):
        del linux_boot_id
        controller_reads.append(pid)
        if len(controller_reads) == 4:
            raise InventoryError("controller process identity is unavailable")
        return controller

    monkeypatch.setattr(writer_inventory, "_record_for_pid", controller_record)
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    output = tmp_path / "inventory.json"

    assert (
        writer_inventory.main(
            [
                "prove-quiescent",
                "--controller-pid",
                str(controller.pid),
                "--controller-start-token",
                controller.start_token,
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert len(controller_reads) == 4
    assert len(proc_list_reads) == 3
    assert not output.exists()


def test_linux_record_permission_error_stays_terminal_when_pid_vanishes(monkeypatch) -> None:
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[PermissionError(), FileNotFoundError(), FileNotFoundError()],
        cmdlines=[],
        gone=True,
    )

    with pytest.raises(InventoryError) as exc_info:
        writer_inventory._linux_record(
            901,
            "boot-fixture",
            fail_closed_on_gone=True,
        )

    assert type(exc_info.value) is InventoryError
    assert str(exc_info.value) == "native process enumeration failed"


def test_linux_record_malformed_identity_stays_terminal_when_pid_vanishes(monkeypatch) -> None:
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[
            "901 (fixture) malformed",
            FileNotFoundError(),
            FileNotFoundError(),
        ],
        cmdlines=[],
        gone=True,
    )

    with pytest.raises(InventoryError) as exc_info:
        writer_inventory._linux_record(
            901,
            "boot-fixture",
            fail_closed_on_gone=True,
        )

    assert type(exc_info.value) is InventoryError
    assert str(exc_info.value) == "native process identity is malformed"


def test_prove_quiescent_exhausted_census_churn_writes_no_proof(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(writer_inventory.time, "sleep", lambda seconds: None)
    proc_list_reads = _install_fake_linux_proc_listing(monkeypatch, [901])
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    monkeypatch.setattr(
        writer_inventory,
        "_record_for_pid",
        lambda *args, **kwargs: writer_inventory.ProcessRecord(
            pid=900,
            ppid=1,
            pgid=900,
            start_token="linux:" + "a" * 64,
            argv=("deploy_channel.sh",),
        ),
    )
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    calls: list[int] = []

    def persistent_churn(pid, boot_id, *, fail_closed_on_gone=False):
        del boot_id, fail_closed_on_gone
        calls.append(pid)
        raise writer_inventory._LinuxCensusIncomplete(
            "native process enumeration failed"
        )

    monkeypatch.setattr(writer_inventory, "_linux_record", persistent_churn)
    output = tmp_path / "inventory.json"

    assert (
        writer_inventory.main(
            [
                "prove-quiescent",
                "--controller-pid",
                "900",
                "--controller-start-token",
                "linux:" + "a" * 64,
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert len(calls) == writer_inventory.LINUX_CENSUS_ATTEMPTS
    assert len(proc_list_reads) == writer_inventory.LINUX_CENSUS_ATTEMPTS
    assert not output.exists()


@pytest.mark.parametrize("refusal", ["live", "unclassified", "permission", "controller"])
def test_prove_quiescent_census_retry_preserves_refusal_matrix(
    monkeypatch, tmp_path, refusal: str
) -> None:
    proc_list_reads = _install_fake_linux_proc_listing(monkeypatch, [901])
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    controller = writer_inventory.ProcessRecord(
        pid=900,
        ppid=1,
        pgid=900,
        start_token="linux:" + "a" * 64,
        argv=("deploy_channel.sh",),
    )
    if refusal == "controller":
        def changed_controller(*args, **kwargs):
            raise InventoryError("deployment controller identity changed")

        monkeypatch.setattr(writer_inventory, "_record_for_pid", changed_controller)
    else:
        monkeypatch.setattr(writer_inventory, "_record_for_pid", lambda *args, **kwargs: controller)
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    calls: list[int] = []

    def refusal_record(pid, boot_id, *, fail_closed_on_gone=False):
        del boot_id, fail_closed_on_gone
        calls.append(pid)
        if refusal == "permission":
            raise InventoryError("native process enumeration failed")
        argv = {
            "live": ("uvicorn", "app.api.app:app"),
            "unclassified": ("python", "-m", "app.future.writer"),
        }[refusal]
        return writer_inventory.ProcessRecord(
            pid=pid,
            ppid=1,
            pgid=pid,
            start_token="linux:" + "b" * 64,
            argv=argv,
        )

    monkeypatch.setattr(writer_inventory, "_linux_record", refusal_record)
    output = tmp_path / "inventory.json"

    with pytest.raises(InventoryError):
        writer_inventory.prove_quiescent(
            controller_pid=controller.pid,
            controller_start_token=controller.start_token,
            output=output,
        )

    assert not output.exists()
    expected_census_calls = 0 if refusal == "controller" else 1 if refusal == "permission" else 2
    assert len(calls) == expected_census_calls
    assert len(proc_list_reads) == expected_census_calls


def test_linux_and_macos_process_identity_parsers_are_strict() -> None:
    fields = ["S", "1", "123", "123", *("0" for _ in range(15)), "456"]
    assert _parse_linux_stat(123, f"123 (bash worker) {' '.join(fields)}") == (
        "S",
        0,
        1,
        123,
        "456",
    )
    mac = _parse_macos_ps_row(
        "  123     1   123 Sun Jul 19 05:36:50 2026     "
        "/bin/bash /opt/pkm/scripts/start_full_system.sh"
    )
    assert mac.pid == 123
    assert mac.ppid == 1
    assert mac.pgid == 123
    assert mac.argv == ("/bin/bash", "/opt/pkm/scripts/start_full_system.sh")
    with pytest.raises(RuntimeError, match="malformed"):
        _parse_macos_ps_row("123 malformed")


def test_linux_record_preserves_empty_argv_positions(monkeypatch) -> None:
    pid = 321
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat],
        cmdlines=[b"\0python\0\0tail\0\0"] * 2,
        executables=["/usr/bin/python3"] * 2,
    )

    record = _linux_record(pid, "boot-fixture")

    assert record is not None
    assert record.argv == ("", "python", "", "tail", "")
    assert record.executable_hint == "/usr/bin/python3"


def test_linux_empty_argv0_uses_executable_hint_for_launcher_role(monkeypatch) -> None:
    pid = 331
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat],
        cmdlines=[b"\0/opt/pkm/scripts/start_full_system.sh\0"] * 2,
        executables=["/bin/bash"] * 2,
    )

    record = _linux_record(pid, "boot-fixture")

    assert record is not None
    assert writer_inventory._native_role(
        record.argv,
        executable_hint=record.executable_hint,
    ) == "start_full_system"


def test_linux_empty_argv0_harmless_executable_has_no_writer_role(monkeypatch) -> None:
    pid = 332
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat],
        cmdlines=[b"\0" + b"30\0"] * 2,
        executables=["/usr/bin/sleep"] * 2,
    )

    record = _linux_record(pid, "boot-fixture")

    assert record is not None
    assert (
        writer_inventory._native_role(
            record.argv,
            executable_hint=record.executable_hint,
        )
        is None
    )


@pytest.mark.parametrize(
    "python_executable",
    ("python", "python3", "python3.12", "/usr/bin/python3"),
)
def test_native_outbox_worker_blocks_quiescence_for_supported_python_aliases(
    monkeypatch, python_executable: str
) -> None:
    controller_pid = 338
    controller_start_token = "linux:" + "a" * 64
    writer_start_token = "linux:" + "b" * 64
    processes = [
        writer_inventory.ProcessRecord(
            pid=controller_pid,
            ppid=1,
            pgid=controller_pid,
            start_token=writer_start_token,
            argv=(python_executable, "-m", "app.cli.outbox_worker"),
        )
    ]
    monkeypatch.setattr(
        writer_inventory,
        "_native_processes",
        lambda *, linux_boot_id: processes,
    )

    unrelated_controller_pgid = 424242

    assert writer_inventory._native_writers(
        controller_pid=controller_pid,
        controller_start_token=controller_start_token,
        controller_pgid=unrelated_controller_pgid,
        linux_boot_id="boot-fixture",
    ) == [
        {
            "domain": "native",
            "role": "outbox-worker",
            "pid": controller_pid,
            "start_token": writer_start_token,
        }
    ]

    processes[0] = writer_inventory.ProcessRecord(
        pid=controller_pid,
        ppid=1,
        pgid=controller_pid,
        start_token=controller_start_token,
        argv=(python_executable, "-m", "app.cli.outbox_worker"),
    )
    assert writer_inventory._native_writers(
        controller_pid=controller_pid,
        controller_start_token=controller_start_token,
        controller_pgid=unrelated_controller_pgid,
        linux_boot_id="boot-fixture",
    ) == []


def test_linux_same_start_exec_transition_retries_to_stable_writer_pair(
    monkeypatch,
) -> None:
    pid = 336
    stat = _linux_stat_fixture(pid)
    harmless = b"\0" + b"30\0"
    writer = b"\0/opt/pkm/scripts/start_full_system.sh\0"
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat, stat, stat],
        cmdlines=[harmless, writer, writer, writer],
        executables=["/usr/bin/sleep", "/bin/bash", "/bin/bash", "/bin/bash"],
    )

    record = _linux_record(pid, "boot-fixture")

    assert record is not None
    assert writer_inventory._native_role(
        record.argv,
        executable_hint=record.executable_hint,
    ) == "start_full_system"


def test_linux_same_start_exec_pair_churn_fails_closed(monkeypatch) -> None:
    pid = 337
    stat = _linux_stat_fixture(pid)
    harmless = b"\0" + b"30\0"
    writer = b"\0/opt/pkm/scripts/start_full_system.sh\0"
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat] * 3,
        cmdlines=[harmless, writer] * 3,
        executables=["/usr/bin/sleep", "/bin/bash"] * 3,
    )

    with pytest.raises(InventoryError, match="exec identity changed"):
        _linux_record(pid, "boot-fixture")


@pytest.mark.parametrize(
    ("state", "flags"),
    [("Z", 0), ("S", PF_KTHREAD)],
)
def test_linux_record_skips_only_stable_inert_empty_processes(
    monkeypatch, state: str, flags: int
) -> None:
    pid = 322
    stat = _linux_stat_fixture(pid, state=state, flags=flags)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat],
        cmdlines=[b""],
    )

    assert _linux_record(pid, "boot-fixture") is None


@pytest.mark.parametrize(
    ("state", "flags"),
    [("Z", 0), ("S", PF_KTHREAD)],
)
def test_linux_controller_lookup_never_skips_inert_processes(
    monkeypatch, state: str, flags: int
) -> None:
    pid = 329
    stat = _linux_stat_fixture(pid, state=state, flags=flags)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat],
        cmdlines=[b""],
    )

    with pytest.raises(InventoryError, match="controller process identity is unavailable"):
        _linux_record(pid, "boot-fixture", strict_controller=True)


def test_linux_record_disappearance_is_skipped_only_after_final_proven_absence(
    monkeypatch,
) -> None:
    pid = 323
    stat = _linux_stat_fixture(pid)
    missing = FileNotFoundError()
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat, missing],
        cmdlines=[missing, missing],
        gone=True,
    )

    assert _linux_record(pid, "boot-fixture") is None


def test_linux_record_snapshot_disappearance_fails_closed(monkeypatch) -> None:
    pid = 338
    stat = _linux_stat_fixture(pid)
    missing = FileNotFoundError()
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat, missing],
        cmdlines=[missing, missing],
        gone=True,
    )

    with pytest.raises(InventoryError, match="enumeration failed"):
        _linux_record(pid, "boot-fixture", fail_closed_on_gone=True)


def test_linux_record_pid_reuse_returns_only_the_new_identity_pair(monkeypatch) -> None:
    pid = 324
    old = _linux_stat_fixture(pid, start_ticks=100)
    new = _linux_stat_fixture(pid, start_ticks=200)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[old, new, new, new],
        cmdlines=[
            b"/bin/bash\0start_full_system.sh\0",
            b"/usr/bin/sleep\0" + b"10\0",
        ],
    )

    record = _linux_record(pid, "boot-fixture")

    assert record is not None
    assert record.argv == ("/usr/bin/sleep", "10")
    assert record.start_token == writer_inventory._digest_token(
        "linux", "boot-fixture", pid, "200"
    )


def test_linux_record_stable_live_empty_cmdline_fails_closed(monkeypatch) -> None:
    pid = 325
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat] * 3,
        cmdlines=[b""] * 3,
    )

    with pytest.raises(InventoryError, match="argv is unavailable"):
        _linux_record(pid, "boot-fixture")


def test_linux_record_stable_missing_terminal_nul_fails_closed(monkeypatch) -> None:
    pid = 326
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat] * 3,
        cmdlines=[b"python"] * 3,
    )

    with pytest.raises(InventoryError, match="argv is malformed"):
        _linux_record(pid, "boot-fixture")


def test_linux_record_missing_nul_then_final_proven_absence_is_skipped(
    monkeypatch,
) -> None:
    pid = 333
    stat = _linux_stat_fixture(pid)
    missing = FileNotFoundError()
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat, stat, stat, missing],
        cmdlines=[b"python", b"python"],
        gone=True,
    )

    assert _linux_record(pid, "boot-fixture") is None


def test_linux_record_three_identity_changes_while_present_fail_closed(
    monkeypatch,
) -> None:
    pid = 334
    stats = [
        _linux_stat_fixture(pid, start_ticks=start_ticks)
        for start_ticks in (100, 200, 200, 300, 300, 400)
    ]
    _install_linux_proc_fixture(
        monkeypatch,
        stats=stats,
        cmdlines=[b"/usr/bin/sleep\0"] * 3,
    )

    with pytest.raises(InventoryError, match="identity changed"):
        _linux_record(pid, "boot-fixture")


@pytest.mark.parametrize(
    "executable",
    [PermissionError(), "relative/bash"],
)
def test_linux_record_empty_argv0_requires_stable_executable_identity(
    monkeypatch, executable
) -> None:
    pid = 335
    stat = _linux_stat_fixture(pid)
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat] * 3,
        cmdlines=[b"\0/opt/pkm/scripts/start_full_system.sh\0"] * 3,
        executables=[executable, executable, executable],
    )

    with pytest.raises(InventoryError, match="executable identity"):
        _linux_record(pid, "boot-fixture")


def test_linux_record_malformed_then_proven_exit_is_skipped(monkeypatch) -> None:
    pid = 327
    missing = FileNotFoundError()
    _install_linux_proc_fixture(
        monkeypatch,
        stats=["malformed", missing, missing],
        cmdlines=[],
        gone=True,
    )

    assert _linux_record(pid, "boot-fixture") is None


def test_linux_record_stable_permission_failure_fails_closed(monkeypatch) -> None:
    pid = 328
    stat = _linux_stat_fixture(pid)
    denied = PermissionError()
    _install_linux_proc_fixture(
        monkeypatch,
        stats=[stat, stat, stat],
        cmdlines=[denied, denied, denied],
    )

    with pytest.raises(InventoryError, match="enumeration failed"):
        _linux_record(pid, "boot-fixture")


def test_linux_snapshot_reads_boot_id_once(monkeypatch) -> None:
    pid = 330
    token = writer_inventory._digest_token("linux", "boot-fixture", pid, "456")
    reads: list[str] = []
    monkeypatch.setattr(writer_inventory.sys, "platform", "linux")
    monkeypatch.setattr(
        writer_inventory,
        "_read_linux_boot_id",
        lambda: reads.append("boot") or "boot-fixture",
    )
    monkeypatch.setattr(
        writer_inventory,
        "_record_for_pid",
        lambda controller_pid, *, linux_boot_id: writer_inventory.ProcessRecord(
            pid=controller_pid,
            ppid=1,
            pgid=controller_pid,
            start_token=token,
            argv=("deploy_channel.sh",),
        ),
    )
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])

    def native_writers(*, controller_pid, controller_start_token, controller_pgid, linux_boot_id):
        assert controller_pid == pid
        assert controller_start_token == token
        assert controller_pgid == pid
        assert linux_boot_id == "boot-fixture"
        return []

    monkeypatch.setattr(writer_inventory, "_native_writers", native_writers)

    assert writer_inventory._snapshot(
        controller_pid=pid,
        controller_start_token=token,
    ) == {"dev": [], "native": [], "prod": [], "test": []}
    assert reads == ["boot"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc contract")
def test_linux_actual_unreaped_zombie_is_inert(tmp_path) -> None:
    child = os.fork()
    if child == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw = (Path("/proc") / str(child) / "stat").read_text(encoding="utf-8")
            if _parse_linux_stat(child, raw)[0] == "Z":
                break
            time.sleep(0.01)
        else:
            pytest.fail("child did not become a zombie within 5 seconds")
        env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
        controller_pid = os.getpid()
        result, _ = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=_controller_token(controller_pid, env=env),
            env=env,
        )
        assert result.returncode == 0, result.stderr
    finally:
        os.waitpid(child, 0)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc contract")
def test_linux_actual_harmless_process_with_empty_argv_is_enumerated(tmp_path) -> None:
    process = subprocess.Popen(
        ["", "-c", "import time; time.sleep(30)", "", "tail", ""],
        executable=sys.executable,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Python 3.13's posix_spawn path rejects empty argv[0]. A new session
        # uses the supported fork/exec path in a separate process group.
        start_new_session=True,
    )
    try:
        assert process.poll() is None
        assert (Path("/proc") / str(process.pid) / "cmdline").read_bytes() == (
            b"\0-c\0import time; time.sleep(30)\0\0tail\0\0"
        )
        env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
        controller_pid = os.getpid()
        result, _ = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=_controller_token(controller_pid, env=env),
            env=env,
        )
        assert result.returncode == 0, result.stderr
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc contract")
def test_linux_actual_empty_argv0_shell_launcher_blocks(tmp_path) -> None:
    """An empty-argv0 launcher must still be detected -- when it is a foreign
    process (its own process group), not a fork inside the controller's own
    tree (Issue #4538: same-process-group launcher forks are excluded).
    """

    env = {**os.environ, "PATH": _empty_docker_path(tmp_path)}
    controller_pid = os.getpid()
    token = _controller_token(controller_pid, env=env)
    launcher = _write_blocking_launcher(tmp_path)
    process = subprocess.Popen(
        ["", str(launcher)],
        executable="/bin/bash",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stdout.read(1) == b"R"
    try:
        result, output = _run_quiescence_helper(
            tmp_path,
            controller_pid=controller_pid,
            controller_token=token,
            env=env,
        )
        assert result.returncode != 0
        assert result.stderr == "host-wide writer inventory is live or racing\n"
        assert not output.exists()
    finally:
        _stop_blocking_launcher(process)


def test_proof_rejects_inventory_controller_identity_not_bound_to_active_lease(tmp_path) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    controller_pid = os.getpid()
    controller_token = _controller_token(controller_pid)
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=controller_pid,
        controller_start_token=controller_token,
    )
    inventory = _write_empty_quiescence_inventory(
        host_global_root=ownership
    )
    payload = json.loads(inventory.read_text(encoding="utf-8"))
    payload["controller"]["start_token"] = "linux:" + "0" * 64
    inventory.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(InstanceStatePreflightError, match="two-pass host-wide"):
        _prove_instance_state_quiescence(
            channel="prod", host_global_root=ownership, inventory_path=inventory
        )


def test_v2_inventory_proof_is_accepted_by_the_production_proof_consumer(tmp_path) -> None:
    state = tmp_path / "state"
    ownership = tmp_path / "ownership"
    state.mkdir()
    ownership.mkdir()
    controller_pid = os.getpid()
    controller_token = _controller_token(controller_pid)
    _begin_instance_state_deployment(
        channel="prod",
        instance_state_root=state,
        host_global_root=ownership,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=controller_pid,
        controller_start_token=controller_token,
    )
    host_only_root = tmp_path / "host-only-vault"
    host_only_root.mkdir()
    quiescence_inventory = _write_empty_quiescence_inventory(
        host_global_root=ownership
    )
    proof = _prove_instance_state_quiescence(
        channel="prod",
        host_global_root=ownership,
        inventory_path=quiescence_inventory,
    )
    inventory = ownership / "legacy-owner-inventory.json"
    inventory.write_text(
        json.dumps(
            _legacy_owner_inventory_payload(
                [{"channel_id": "prod", "root": str(host_only_root)}]
            )
        ),
        encoding="utf-8",
    )
    os.chmod(inventory, 0o600)
    proof = _bind_legacy_owner_inventory_to_proof(
        inventory_path=inventory,
        quiescence_proof=proof,
        channel="prod",
        host_global_root=ownership,
    )
    host_only_root.rmdir()
    layout = InstanceStateLayout.for_channel(state, "prod")
    layout.ensure()
    owners = _load_legacy_owner_inventory(
        inventory,
        registry=VaultRegistryStore(layout.registry_path).load(),
        channel="prod",
        quiescence_proof=proof,
    )
    assert [(owner.channel_id, owner.root) for owner in owners] == [
        ("prod", host_only_root)
    ]
    assert owners[0].root_identity.startswith("inode:")
    assert owners[0].ancestor_identities

    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for root in (state, ownership)
        for path in root.rglob("*")
        if path.is_file() and path != inventory
    }
    forged = json.loads(inventory.read_text(encoding="utf-8"))
    forged["source_evidence"]["owner_identities"][0]["identity"] = "inode:1:2"
    inventory.write_text(json.dumps(forged), encoding="utf-8")
    os.chmod(inventory, 0o600)
    with pytest.raises(
        InstanceStatePreflightError,
        match="complete drained legacy-owner inventory is required",
    ):
        _load_legacy_owner_inventory(
            inventory,
            registry=VaultRegistryStore(layout.registry_path).load(),
            channel="prod",
            quiescence_proof=proof,
        )
    after = {
        path.relative_to(tmp_path): path.read_bytes()
        for root in (state, ownership)
        for path in root.rglob("*")
        if path.is_file() and path != inventory
    }
    assert after == before


def test_owner_inventory_reader_retries_transient_truncated_projection(
    tmp_path,
    monkeypatch,
) -> None:
    inventory = tmp_path / "legacy-owner-inventory.json"
    inventory.write_text(
        json.dumps(
            _legacy_owner_inventory_payload(
                [{"channel_id": "prod", "root": str(tmp_path / "vault")}]
            )
        ),
        encoding="utf-8",
    )
    inventory.chmod(0o600)
    original_read_bytes = Path.read_bytes
    truncated_reads = 0

    def read_with_transient_projection(path: Path) -> bytes:
        nonlocal truncated_reads
        if path == inventory and truncated_reads == 0:
            truncated_reads += 1
            return b'{"schema":"agentic-pkm.legacy-owner-inventory.v1"'
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_with_transient_projection)

    payload = runtime_module._load_legacy_owner_inventory_payload(inventory)

    assert truncated_reads == 1
    assert payload["inventory_complete"] is True


def test_registry_volume_and_preflight_cover_all_consumers(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "dev")
    layout.ensure()
    VaultRegistryStore(layout.registry_path).load()
    receipt = preflight_instance_state(
        layout,
        consumer_paths={
            "api": layout.registry_path,
            "worker": layout.registry_path,
            "watcher": layout.registry_path,
            "heimdal-capture-watch": layout.registry_path,
        },
    )
    assert set(receipt.consumers) == {"api", "worker", "watcher", "heimdal-capture-watch"}
    with pytest.raises(InstanceStatePreflightError):
        preflight_instance_state(layout, consumer_paths={"api": layout.registry_path})
    with pytest.raises(InstanceStatePreflightError, match="resolve identically"):
        preflight_instance_state(
            layout,
            consumer_paths={name: layout.registry_path for name in receipt.consumers} | {"worker": tmp_path / "elsewhere"},
        )

    compose = _load_compose(Path(__file__).resolve().parents[2] / "docker-compose.yaml")
    assert "instance-state" in compose["volumes"]
    init = compose["services"]["instance-state-init"]
    assert "instance-state:/app/instance-state" in init["volumes"]
    assert (
        "./scripts/scalar_rollback_native.sh:/app/scripts/scalar_rollback_native.sh:ro"
        in init["volumes"]
    )
    assert any(
        isinstance(mount, dict)
        and mount.get("target") == "/app/instance-ownership"
        for mount in init["volumes"]
    )
    for consumer in receipt.consumers:
        service = compose["services"][consumer]
        assert "instance-state:/app/instance-state" in service["volumes"]
        assert any(
            isinstance(mount, dict)
            and mount.get("target") == "/app/instance-ownership"
            for mount in service["volumes"]
        )
        assert "app.instance.runtime preflight" in service["command"][2]
        assert "INSTANCE_STATE_LEGACY_ROLLBACK" in service["command"][2]
        assert f"--consumer {consumer}" in service["command"][2]
        assert service["depends_on"]["instance-state-init"]["condition"] == "service_completed_successfully"


def test_recovery_resumes_tombstone_materialization_after_complete_registration(tmp_path) -> None:
    """A crash after the live registration still commits expected tombstones."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    state_mount = tmp_path / "instance-state"
    layout = InstanceStateLayout.for_channel(state_mount, "test")
    layout.ensure()
    registry = VaultRegistryStore(layout.registry_path)
    registry.load()
    live_root = tmp_path / "live-vault"
    retired_root = tmp_path / "retired-vault"
    live_root.mkdir()
    retired_root.mkdir()
    owner = LegacyOwner("test", "binding-live", live_root)

    class Ledger:
        def __init__(self) -> None:
            self.root = tmp_path / "host-global"
            self.root.mkdir(mode=0o700, exist_ok=True)

        @contextmanager
        def _locked(self, **_kwargs):
            yield

        def _load_or_create_key_locked(self, *, allow_create):
            assert allow_create is False
            return object()

        def _load_or_create_ledger_locked(self, _key, *, allow_create, allow_legacy):
            assert allow_create is False
            assert allow_legacy is True
            return SimpleNamespace(
                tombstones={
                    "binding-retired": SimpleNamespace(channel_id="test", sealed_root="retired"),
                },
                transfer_lineage=(),
            )

        def _open_root(self, sealed_root, _key):
            assert sealed_root == "retired"
            return retired_root

    materialized = _materialize_authenticated_channel_registrations(
        channel="test",
        registry=registry,
        ledger=Ledger(),
        owners=(owner,),
        owners_authenticated=True,
    )
    assert set(materialized.registrations) == {"binding-live"}
    assert set(materialized.removal_tombstones) == {"binding-retired"}
    assert materialized.removal_tombstones["binding-retired"].path == str(retired_root)

    retry = _materialize_authenticated_channel_registrations(
        channel="test",
        registry=registry,
        ledger=Ledger(),
        owners=(owner,),
        owners_authenticated=True,
    )
    assert retry == materialized


def _completed_authenticated_registration_fixture(tmp_path):
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    vault = tmp_path / "vault"
    vault.mkdir()
    original = runtime.bootstrap_env_binding(vault_root=vault, watcher_vault_path=vault)
    registration = replace(
        original,
        vault_id=original.vault_id or "vault-retained",
        local_instance_id=original.local_instance_id or "local-retained",
        vault_name="Retained vault",
        last_opened_at="2026-10-18T08:58:55Z",
        extensions={
            "status": "initialized",
            "contentEpoch": 1,
            "provenance": "authenticated_legacy_owner_inventory",
        },
    )
    runtime.registry.update_registration(
        registration, _capability=STORAGE_MUTATION_CAPABILITY,
    )
    runtime.ledger.bootstrap_legacy_owners(
        [], inventory_complete=True, writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    return runtime, vault, registration


def test_materializer_accepts_identity_completed_authenticated_registration(tmp_path) -> None:
    """Normal finalization preserves identities completed after receipt recovery."""
    runtime, vault, registration = _completed_authenticated_registration_fixture(tmp_path)
    missing_legacy = tmp_path / "missing-legacy.md"
    proof, receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=runtime.ledger.root,
        legacy_path=missing_legacy,
        owners=[{
            "channel_id": "test",
            "vault_binding_id": registration.vault_binding_id,
            "root": str(vault),
        }],
    )
    before = {
        path: path.read_bytes()
        for path in (
            runtime.registry.path, runtime.registry.snapshot_path,
            runtime.registry.snapshot_checksum_path, runtime.registry.rollback_export_path,
        )
    }
    # Finalization consumes host-proven identity without a content-root mount.
    vault.rename(tmp_path / "vault-unmounted")
    result = _finish_instance_state_deployment(
        channel="test",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=runtime.ledger.root,
        legacy_path=missing_legacy,
        inventory_path=receipt,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )
    assert result["restart_fence_cleared"] is True
    assert runtime.registry.load().registrations[registration.vault_binding_id] == registration
    assert {path: path.read_bytes() for path in before} == before
    assert (tmp_path / "backup/vault-registry.md").read_bytes() == before[runtime.registry.path]
    assert not _deployment_lease_path(runtime.ledger.root).exists()
    assert not (runtime.ledger.root / "deployment-quiescence-proof.json").exists()


@pytest.mark.parametrize("drift", [
    "path", "ref", "status", "content_epoch", "extra_extension", "vault_id_only", "local_id_only",
    "reconstruction_completion",
])
def test_materializer_rejects_divergent_authenticated_registration(tmp_path, drift) -> None:
    """Metadata completion cannot conceal authority drift or a partial identity."""
    runtime, vault, registration = _completed_authenticated_registration_fixture(tmp_path)
    if drift == "path":
        divergent = replace(registration, path=str(tmp_path / "foreign-vault"))
    elif drift == "ref":
        divergent = replace(registration, ref="path:/foreign-vault")
    elif drift == "vault_id_only":
        divergent = replace(registration, local_instance_id=None)
    elif drift == "local_id_only":
        divergent = replace(registration, vault_id=None)
    elif drift == "reconstruction_completion":
        divergent = registration
    else:
        key, value = {
            "status": ("status", "provisional"),
            "content_epoch": ("contentEpoch", 2),
            "extra_extension": ("unproven", True),
        }[drift]
        divergent = replace(registration, extensions=registration.extensions | {key: value})
    runtime.registry.commit_state(
        registrations={registration.vault_binding_id: divergent},
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*") if path.is_file()
    }
    with pytest.raises(InstanceStatePreflightError, match="registry entry does not match its binding"):
        _materialize_authenticated_channel_registrations(
            channel="test", registry=runtime.registry, ledger=runtime.ledger,
            owners=(LegacyOwner("test", registration.vault_binding_id, vault),),
            owners_authenticated=drift == "reconstruction_completion",
        )
    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*") if path.is_file()
    } == before


def test_recovery_rejects_complete_divergent_registration(tmp_path) -> None:
    """A complete-looking generation must still match the owner receipt."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    layout.ensure()
    registry = VaultRegistryStore(layout.registry_path)
    registry.load()
    expected_root = tmp_path / "expected-vault"
    foreign_root = tmp_path / "foreign-vault"
    expected_root.mkdir()
    foreign_root.mkdir()
    owner = LegacyOwner("test", "binding-live", expected_root)
    registry.register(
        VaultRegistration(
            vault_binding_id="binding-live",
            ref=f"path:{foreign_root}",
            path=str(foreign_root),
            extensions={
                "status": "initialized",
                "contentEpoch": 1,
                "provenance": "authenticated_legacy_owner_inventory",
            },
        ),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    before = registry.load()

    class Ledger:
        def __init__(self) -> None:
            self.root = tmp_path / "host-global"
            self.root.mkdir(mode=0o700)

        @contextmanager
        def _locked(self, **_kwargs):
            yield

        def _load_or_create_key_locked(self, *, allow_create):
            assert allow_create is False
            return object()

        def _load_or_create_ledger_locked(self, _key, *, allow_create, allow_legacy):
            assert allow_create is False
            assert allow_legacy is True
            return SimpleNamespace(tombstones={}, transfer_lineage=())

    with pytest.raises(
        InstanceStatePreflightError,
        match="registry entry does not match its binding",
    ):
        _materialize_authenticated_channel_registrations(
            channel="test",
            registry=registry,
            ledger=Ledger(),
            owners=(owner,),
            owners_authenticated=True,
        )

    assert registry.load() == before


def test_recovery_authenticates_explicit_owner_before_partial_registry_write(
    tmp_path,
) -> None:
    """A divergent explicit binding refuses before materializing a registry."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    layout.ensure()
    registry = VaultRegistryStore(layout.registry_path)
    before = registry.load()
    owner_root = tmp_path / "unproven-vault"
    owner_root.mkdir()
    owner = LegacyOwner("test", "binding-live", owner_root)

    class Ledger:
        def __init__(self) -> None:
            self.root = tmp_path / "host-global"
            self.root.mkdir(mode=0o700)

        @contextmanager
        def _locked(self, **_kwargs):
            yield

        def _load_or_create_key_locked(self, *, allow_create):
            assert allow_create is False
            return object()

        def _load_or_create_ledger_locked(self, _key, *, allow_create, allow_legacy):
            assert allow_create is False
            assert allow_legacy is True
            return SimpleNamespace(tombstones={}, transfer_lineage=())

        def resolve_live_owner_bindings(self, *_args, **_kwargs):
            raise LedgerError("owner root is not leased")

        def recover_or_require_active_from_host_receipt(self, *_args, **_kwargs):
            raise LedgerError("receipt does not match the bound root")

    with pytest.raises(
        InstanceStatePreflightError,
        match="does not match an active ownership lease",
    ):
        _materialize_authenticated_channel_registrations(
            channel="test",
            registry=registry,
            ledger=Ledger(),
            owners=(owner,),
        )

    assert registry.load() == before


def test_recovery_preserves_established_transfer_lineage(tmp_path) -> None:
    """A missing TEST registry retains completed host-ledger transfer lineage."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    layout.ensure()
    registry = VaultRegistryStore(layout.registry_path)
    registry.load()
    live_root = tmp_path / "transferred-vault"
    live_root.mkdir()
    owner = LegacyOwner("test", "binding-destination", live_root)

    class Ledger:
        def __init__(self) -> None:
            self.root = tmp_path / "host-global"
            self.root.mkdir(mode=0o700)

        @contextmanager
        def _locked(self, **_kwargs):
            yield

        def _load_or_create_key_locked(self, *, allow_create):
            assert allow_create is False
            return object()

        def _load_or_create_ledger_locked(self, _key, *, allow_create, allow_legacy):
            assert allow_create is False
            assert allow_legacy is True
            return SimpleNamespace(
                tombstones={},
                transfer_lineage=(SimpleNamespace(
                    transfer_id="transfer-1",
                    source_channel_id="dev",
                    source_binding_id="binding-source",
                    destination_channel_id="test",
                    destination_binding_id="binding-destination",
                ),),
            )

    materialized = _materialize_authenticated_channel_registrations(
        channel="test",
        registry=registry,
        ledger=Ledger(),
        owners=(owner,),
        owners_authenticated=True,
    )
    assert len(materialized.transfer_lineage) == 1
    lineage = materialized.transfer_lineage[0]
    assert lineage.ownership_transfer_id == "transfer-1"
    assert lineage.source_channel_id == "dev"
    assert lineage.destination_channel_id == "test"
    assert lineage.destination_binding_id == "binding-destination"


def test_missing_established_registry_remains_fail_closed_after_recovery_support(tmp_path) -> None:
    """The new TEST producer does not weaken ordinary consumer preflight."""
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    layout.ensure()
    store = VaultRegistryStore(layout.registry_path)
    store.load()
    layout.registry_path.unlink()
    store.snapshot_path.unlink()
    store.snapshot_checksum_path.unlink()

    with pytest.raises(InstanceStatePreflightError, match="producer has not initialized"):
        preflight_instance_state(
            layout,
            consumer_paths={
                "api": layout.registry_path,
                "worker": layout.registry_path,
                "watcher": layout.registry_path,
                "heimdal-capture-watch": layout.registry_path,
            },
        )


def test_missing_instance_state_recovery_rebuilds_dormant_registry_from_ledger(
    tmp_path, monkeypatch,
) -> None:
    """The explicit TEST producer reconstructs only an existing dormant binding."""
    import app.instance.legacy_owner_recovery as recovery_module

    def refuse_native_observation(*_args, **_kwargs):
        raise AssertionError("Compose producer attempted native controller observation")

    monkeypatch.setattr(
        recovery_module, "require_test_controller", refuse_native_observation,
    )

    state_mount = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    host_ownership_source = tmp_path / "host-ownership-source"
    layout = InstanceStateLayout.for_channel(state_mount, "test")
    runtime = InstanceRegistryRuntime.for_paths(layout, host_global_root)
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root,
        watcher_vault_path=vault_root,
    )
    legacy_path = tmp_path / "missing-legacy.md"
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        owners=[
            {
                "channel_id": "test",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(vault_root.resolve()),
            }
        ],
    )
    # The mounted instance-state producer deliberately has no content-root
    # mount. It must consume the proof-bound host identity instead of stat'ing
    # the native path in its container namespace.
    shutil.rmtree(vault_root)
    # Simulate the source-recovery reset's lost volume while preserving the
    # host-global ownership authority and its stopped-window proof.
    shutil.rmtree(layout.root)
    state_mount.chmod(0o700)
    recovery_receipt = host_global_root / (
        "test-instance-state-recovery-" + "11111111-1111-4111-8111-111111111111" + ".json"
    )
    candidate_revision = "a" * 40
    candidate_digest = "sha256:" + "a" * 64
    source_operation_id = "22222222-2222-4222-8222-222222222222"
    ledger_sha256 = hashlib.sha256(runtime.ledger.path.read_bytes()).hexdigest()
    request_payload = {
        "schema": "test-instance-state-recovery.v2",
        "channel": "test",
        "source_operation_id": source_operation_id,
        "failed_successor_operation_id": "11111111-1111-4111-8111-111111111111",
        "candidate_revision": candidate_revision,
        "candidate_image_digest": candidate_digest,
        "authority_cutover": {
            "binding_id": registration.vault_binding_id,
            "root": str(vault_root.resolve()),
            "ownership_root": str(host_ownership_source.resolve()),
        },
        "disposition": "complete",
        "owner_receipt_sha256": hashlib.sha256(owner_receipt.read_bytes()).hexdigest(),
        "quiescence_proof_sha256": hashlib.sha256(
            (host_global_root / "deployment-quiescence-proof.json").read_bytes()
        ).hexdigest(),
        "ledger_sha256": ledger_sha256,
    }
    recovery_receipt.write_text(
        json.dumps(request_payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    recovery_receipt.chmod(0o600)

    # Simulate a crash before the registry's main file was published: the
    # canonical transaction journal contains a valid prepared empty generation
    # but no registry artifacts are visible yet.  Recovery must roll this back
    # first, then continue the authenticated dormant materialization.
    import app.instance.vault_registry as vault_registry_module

    layout.root.mkdir(mode=0o700)
    recovered_store = VaultRegistryStore(layout.registry_path)
    empty_snapshot = recovered_store._empty_snapshot()
    empty_payload = vault_registry_module._render_markdown_settings(
        recovered_store._frontmatter_from_snapshot(empty_snapshot),
        "# Instance Vault Registry\nMechanical instance-local state; registration does not grant vault authority.\n",
    ).encode("utf-8")
    empty_generation = {
        recovered_store.path: empty_payload,
        recovered_store.snapshot_path: empty_payload,
        recovered_store.snapshot_checksum_path: (
            hashlib.sha256(empty_payload).hexdigest() + "\n"
        ).encode("ascii"),
        recovered_store.rollback_export_path: recovered_store._rollback_export_payload(
            empty_snapshot
        ),
        recovered_store.scalar_rollback_session_path: None,
    }
    empty_previous = {path: None for path in empty_generation}
    vault_registry_module._atomic_private_write(
        recovered_store.transaction_path,
        recovered_store._transaction_manifest("prepared", empty_previous, empty_generation),
    )

    result = recovery_module.reconstruct_missing_test_instance_state(
        channel="test",
        failed_operation_id=request_payload["failed_successor_operation_id"],
        source_operation_id=request_payload["source_operation_id"],
        candidate_revision=candidate_revision,
        candidate_image_digest=candidate_digest,
        authority_binding_id=registration.vault_binding_id,
        authority_root=str(vault_root.resolve()),
        authority_ownership_root=str(host_ownership_source.resolve()),
        instance_state_root=state_mount,
        host_global_root=host_global_root,
        recovery_receipt_path=recovery_receipt,
        owner_receipt_path=owner_receipt,
        expected_owner_receipt_sha256=request_payload["owner_receipt_sha256"],
        quiescence_proof_path=host_global_root / "deployment-quiescence-proof.json",
        expected_quiescence_proof_sha256=request_payload["quiescence_proof_sha256"],
        expected_ledger_sha256=request_payload["ledger_sha256"],
        authority_ownership_mount_root=str(host_global_root.resolve()),
    )

    assert result["activation"] == "inactive_fenced"
    restored = VaultRegistryStore(layout.registry_path).load()
    assert restored.authority == "dormant"
    assert restored.revision == 1
    assert set(restored.registrations) == {registration.vault_binding_id}
    assert preflight_instance_state(
        layout,
        consumer_paths={
            "api": layout.registry_path,
            "worker": layout.registry_path,
            "watcher": layout.registry_path,
            "heimdal-capture-watch": layout.registry_path,
        },
    ).registry_path == str(layout.registry_path.resolve())
    # Simulate a crash after the registry transaction became durable but before
    # the recovery result marker was observed.  The retry must use the store's
    # canonical journal recovery path instead of read_existing(), which is
    # intentionally fail-closed for this crash window.
    recovered_store = VaultRegistryStore(layout.registry_path)
    generation = {
        path: path.read_bytes() if path.exists() else None
        for path in recovered_store._transaction_artifacts().values()
    }
    vault_registry_module._atomic_private_write(
        recovered_store.transaction_path,
        recovered_store._transaction_manifest("committed", generation, generation),
    )
    assert recovery_module.reconstruct_missing_test_instance_state(
        channel="test",
        failed_operation_id=request_payload["failed_successor_operation_id"],
        source_operation_id=request_payload["source_operation_id"],
        candidate_revision=candidate_revision,
        candidate_image_digest=candidate_digest,
        authority_binding_id=registration.vault_binding_id,
        authority_root=str(vault_root.resolve()),
        authority_ownership_root=str(host_ownership_source.resolve()),
        instance_state_root=state_mount,
        host_global_root=host_global_root,
        recovery_receipt_path=recovery_receipt,
        owner_receipt_path=owner_receipt,
        expected_owner_receipt_sha256=request_payload["owner_receipt_sha256"],
        quiescence_proof_path=host_global_root / "deployment-quiescence-proof.json",
        expected_quiescence_proof_sha256=request_payload["quiescence_proof_sha256"],
        expected_ledger_sha256=request_payload["ledger_sha256"],
        authority_ownership_mount_root=str(host_global_root.resolve()),
    ) == result

    # Both marker-present and marker-lost retries must revalidate the durable
    # generation before any write. Matching IDs and provenance cannot make a
    # foreign path/ref acceptable.
    result_marker = host_global_root / (
        "test-instance-state-recovery-result-"
        + request_payload["failed_successor_operation_id"]
        + ".json"
    )
    foreign_root = tmp_path / "foreign-vault"
    foreign_root.mkdir()
    current = recovered_store.load()
    binding_id = registration.vault_binding_id
    divergent = replace(
        current.registrations[binding_id],
        ref=f"path:{foreign_root}",
        path=str(foreign_root),
    )
    recovered_store.commit_state(
        registrations=dict(current.registrations) | {binding_id: divergent},
        expected_revision=current.revision,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    def retry_divergent_generation() -> dict[str, object]:
        return recovery_module.reconstruct_missing_test_instance_state(
            channel="test",
            failed_operation_id=request_payload["failed_successor_operation_id"],
            source_operation_id=request_payload["source_operation_id"],
            candidate_revision=candidate_revision,
            candidate_image_digest=candidate_digest,
            authority_binding_id=registration.vault_binding_id,
            authority_root=str(vault_root.resolve()),
            authority_ownership_root=str(host_ownership_source.resolve()),
            instance_state_root=state_mount,
            host_global_root=host_global_root,
            recovery_receipt_path=recovery_receipt,
            owner_receipt_path=owner_receipt,
            expected_owner_receipt_sha256=request_payload["owner_receipt_sha256"],
            quiescence_proof_path=host_global_root
            / "deployment-quiescence-proof.json",
            expected_quiescence_proof_sha256=request_payload[
                "quiescence_proof_sha256"
            ],
            expected_ledger_sha256=request_payload["ledger_sha256"],
            authority_ownership_mount_root=str(host_global_root.resolve()),
        )

    protected_before = {
        path: path.read_bytes()
        for path in (
            recovered_store.path,
            recovered_store.snapshot_path,
            recovered_store.snapshot_checksum_path,
            recovered_store.rollback_export_path,
        )
    }
    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        retry_divergent_generation()
    assert {
        path: path.read_bytes() for path in protected_before
    } == protected_before
    assert result_marker.exists()

    result_marker.unlink()
    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        retry_divergent_generation()
    assert not result_marker.exists()


def test_missing_instance_state_recovery_requires_complete_unchanged_test_ledger(
    tmp_path,
) -> None:
    """Owner evidence must cover the exact active TEST ledger on every pass."""
    from app.instance.legacy_owner_recovery import (
        validate_missing_test_instance_state_recovery_authority,
    )

    state_mount = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    layout = InstanceStateLayout.for_channel(state_mount, "test")
    runtime = InstanceRegistryRuntime.for_paths(layout, host_global_root)
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root,
    )
    _, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[{
            "channel_id": "test",
            "vault_binding_id": registration.vault_binding_id,
            "root": str(vault_root.resolve()),
        }],
    )
    proof_path = host_global_root / "deployment-quiescence-proof.json"
    values = {
        "host_global_root": host_global_root,
        "authority_binding_id": registration.vault_binding_id,
        "authority_root": str(vault_root.resolve()),
        "owner_receipt_path": owner_receipt,
        "expected_owner_receipt_sha256": hashlib.sha256(
            owner_receipt.read_bytes()
        ).hexdigest(),
        "quiescence_proof_path": proof_path,
        "expected_quiescence_proof_sha256": hashlib.sha256(
            proof_path.read_bytes()
        ).hexdigest(),
    }
    ledger_sha256 = validate_missing_test_instance_state_recovery_authority(
        **values
    )

    extra_root = tmp_path / "unrepresented-vault"
    extra_root.mkdir()
    runtime.ledger.reserve(
        channel_id="test", vault_binding_id="unrepresented-binding",
        root=extra_root, _capability=STORAGE_MUTATION_CAPABILITY,
    )
    runtime.ledger.activate(
        "unrepresented-binding", _capability=STORAGE_MUTATION_CAPABILITY,
    )

    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        validate_missing_test_instance_state_recovery_authority(
            **values, expected_ledger_sha256=ledger_sha256,
        )


def test_missing_instance_state_recovery_preflight_never_recovers_key_rotation(
    tmp_path,
) -> None:
    """The advertised read-only proof refuses pending rotation byte-for-byte."""
    from app.instance.legacy_owner_recovery import (
        validate_missing_test_instance_state_recovery_authority,
    )

    state_mount = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    layout = InstanceStateLayout.for_channel(state_mount, "test")
    runtime = InstanceRegistryRuntime.for_paths(layout, host_global_root)
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root,
    )
    _, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[{
            "channel_id": "test",
            "vault_binding_id": registration.vault_binding_id,
            "root": str(vault_root.resolve()),
        }],
    )
    proof_path = host_global_root / "deployment-quiescence-proof.json"
    values = {
        "host_global_root": host_global_root,
        "authority_binding_id": registration.vault_binding_id,
        "authority_root": str(vault_root.resolve()),
        "owner_receipt_path": owner_receipt,
        "expected_owner_receipt_sha256": hashlib.sha256(
            owner_receipt.read_bytes()
        ).hexdigest(),
        "quiescence_proof_path": proof_path,
        "expected_quiescence_proof_sha256": hashlib.sha256(
            proof_path.read_bytes()
        ).hexdigest(),
    }
    validate_missing_test_instance_state_recovery_authority(**values)
    with pytest.raises(RuntimeError, match="injected crash after key_commit"):
        runtime.ledger.rotate_key(
            precondition=lambda _snapshot, _roots: None,
            crash_after="key_commit",
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
    before = {
        "key": runtime.ledger.key_path.read_bytes(),
        "ledger": runtime.ledger.path.read_bytes(),
        "rotation": runtime.ledger.rotation_path.read_bytes(),
    }

    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        validate_missing_test_instance_state_recovery_authority(
            **values,
            expected_ledger_sha256=hashlib.sha256(before["ledger"]).hexdigest(),
        )

    assert runtime.ledger.key_path.read_bytes() == before["key"]
    assert runtime.ledger.path.read_bytes() == before["ledger"]
    assert runtime.ledger.rotation_path.read_bytes() == before["rotation"]


def test_missing_instance_state_recovery_rejects_stale_controller_proof(
    tmp_path, monkeypatch,
) -> None:
    """A stale native controller identity cannot authorize reconstruction."""
    from app.instance.legacy_owner_recovery import (
        validate_missing_test_instance_state_recovery_host_authority,
    )

    host_global_root = tmp_path / "host-global"
    layout = InstanceStateLayout.for_channel(tmp_path / "instance-state", "test")
    runtime = InstanceRegistryRuntime.for_paths(layout, host_global_root)
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root,
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[{
            "channel_id": "test",
            "vault_binding_id": registration.vault_binding_id,
            "root": str(vault_root.resolve()),
        }],
    )
    proof_path = host_global_root / "deployment-quiescence-proof.json"
    values = {
        "host_global_root": host_global_root,
        "authority_binding_id": registration.vault_binding_id,
        "authority_root": str(vault_root.resolve()),
        "owner_receipt_path": owner_receipt,
        "expected_owner_receipt_sha256": hashlib.sha256(
            owner_receipt.read_bytes()
        ).hexdigest(),
        "quiescence_proof_path": proof_path,
        "expected_quiescence_proof_sha256": hashlib.sha256(
            proof_path.read_bytes()
        ).hexdigest(),
    }
    monkeypatch.setattr(
        writer_inventory,
        "controller_token",
        lambda _pid: "linux:" + "0" * 64,
    )
    monkeypatch.setattr(
        writer_inventory,
        "controller_namespace_digest",
        lambda _pid, _roots=(): "0" * 64,
    )
    validate_missing_test_instance_state_recovery_host_authority(**values)
    hidden_root = tmp_path / "vault-outside-host-view"
    vault_root.rename(hidden_root)
    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        validate_missing_test_instance_state_recovery_host_authority(**values)
    hidden_root.rename(vault_root)
    before = {
        path.relative_to(host_global_root): path.read_bytes()
        for path in host_global_root.rglob("*") if path.is_file()
    }
    monkeypatch.setattr(
        writer_inventory,
        "controller_token",
        lambda _pid: "darwin:" + "f" * 64,
    )
    with pytest.raises(
        InstanceStatePreflightError,
        match="TEST dormant ownership preparation refused",
    ):
        validate_missing_test_instance_state_recovery_host_authority(
            **values,
        )
    after = {
        path.relative_to(host_global_root): path.read_bytes()
        for path in host_global_root.rglob("*") if path.is_file()
    }
    assert after == before


def test_runtime_preflight_rejects_foreign_channel_host_global_lease_without_mutation(
    tmp_path,
) -> None:
    host_global_root = tmp_path / "host-global"
    prod_state_root = tmp_path / "prod-state"
    prod_layout = InstanceStateLayout.for_channel(prod_state_root, "prod")
    prod_runtime = InstanceRegistryRuntime.for_paths(prod_layout, host_global_root)
    prod_vault = tmp_path / "prod-vault"
    prod_vault.mkdir()
    prod_runtime.bootstrap_env_binding(
        vault_root=prod_vault,
        watcher_vault_path=prod_vault,
    )
    prod_runtime.ledger.bootstrap_legacy_owners(
        [], inventory_complete=True, writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    dev_state_root = tmp_path / "dev-state"
    dev_state_root.mkdir()
    _begin_instance_state_deployment(
        channel="dev",
        instance_state_root=dev_state_root,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "legacy.md",
        controller_pid=os.getpid(),
        controller_start_token="linux:" + "0" * 64,
    )
    protected_paths = tuple(
        path
        for path in (
            prod_layout.registry_path,
            prod_runtime.ledger.key_path,
            prod_runtime.ledger.path,
            _deployment_lease_path(host_global_root),
            _deployment_fence_path(host_global_root, "dev"),
        )
        if path.exists()
    )
    before = {path: path.read_bytes() for path in protected_paths}

    with pytest.raises(RegistryError, match="host-global deployment lease"):
        _preflight_runtime(
            channel="prod",
            instance_state_root=prod_state_root,
            host_global_root=host_global_root,
            consumer="worker",
        )

    assert {path: path.read_bytes() for path in protected_paths} == before
    _deployment_lease_path(host_global_root).unlink()
    (host_global_root / "deployment-host-global-lease.json").unlink()
    _deployment_fence_path(host_global_root, "dev").unlink()
    assert (
        _preflight_runtime(
            channel="prod",
            instance_state_root=prod_state_root,
            host_global_root=host_global_root,
            consumer="worker",
        )
        == 0
    )


def test_previous_image_without_runtime_preflight_module_uses_only_explicit_safe_rollback(
    tmp_path,
) -> None:
    compose = _load_compose(REPO_ROOT / "docker-compose.yaml")
    command = compose["services"]["api"]["command"][2]
    ownership = tmp_path / "ownership"
    runtime_tmp = tmp_path / "runtime-tmp"
    ownership.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python"
    fake_python.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"${1:-}\" = -c ]; then exit 1; fi\n"
        "exit 91\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    executable = command.replace("$$", "$").replace("/app/tmp", str(runtime_tmp)).replace(
        "/app/instance-ownership", str(ownership)
    ).replace("exec bash /app/scripts/start_api.sh", "printf rollback-started")
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "PKM_ENVIRONMENT": "prod",
        "INSTANCE_STATE_LEGACY_ROLLBACK": "1",
    }

    ordinary_start = subprocess.run(
        ["/bin/bash", "-c", executable],
        env={**env, "INSTANCE_STATE_LEGACY_ROLLBACK": "0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert ordinary_start.returncode != 0
    assert "unavailable outside an explicit rollback" in ordinary_start.stderr

    safe = subprocess.run(
        ["/bin/bash", "-c", executable],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert safe.returncode == 0, safe.stderr
    assert safe.stdout == "rollback-started"

    for blocked_path in (
        ownership / "deployment-public" / "deployment-host-global-lease.json",
        ownership / "deployment-host-global-lease.json",
        ownership / "deployment-dev-restart-fence.json",
    ):
        blocked_path.parent.mkdir(parents=True, exist_ok=True)
        blocked_path.write_text("{}", encoding="utf-8")
        blocked = subprocess.run(
            ["/bin/bash", "-c", executable],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert blocked.returncode != 0
        assert blocked.stdout == ""
        blocked_path.unlink()


def test_host_global_bind_source_resolves_identically_across_checkouts_and_channels(
    tmp_path,
) -> None:
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    assert resolver.is_file()
    home = tmp_path / "home"
    home.mkdir()
    resolved = []
    for checkout in (tmp_path / "checkout-a", tmp_path / "checkout-b"):
        checkout.mkdir()
        env = {
            **os.environ,
            "HOME": str(home),
            "XDG_STATE_HOME": "",
        }
        # The Makefile exports this as a host-global value. The resolver must
        # still derive the path from the subprocess' HOME when no explicit
        # value is supplied, so do not let the parent test runner pre-seed it.
        env.pop("INSTANCE_OWNERSHIP_HOST_STATE_DIR", None)
        env.pop("LOCAL_UID", None)
        env.pop("LOCAL_GID", None)
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                f"source '{resolver}'; prepare_instance_ownership_host_state_dir; printf %s \"$INSTANCE_OWNERSHIP_HOST_STATE_DIR\"",
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        resolved.append(result.stdout)
    assert resolved == [
        str(home / ".local/state/agentic-pkm/instance-ownership"),
        str(home / ".local/state/agentic-pkm/instance-ownership"),
    ]
    relative = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; resolve_instance_ownership_host_state_dir",
        ],
        env={**os.environ, "INSTANCE_OWNERSHIP_HOST_STATE_DIR": "relative/state"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert relative.returncode == 64
    assert "must be an absolute host path" in relative.stderr
    for launcher in (
        "scripts/deploy_channel.sh",
        "scripts/start_full_system.sh",
        "scripts/cold_boot.sh",
        "scripts/dev_bootstrap.sh",
        "scripts/run_alpha_stack.sh",
        "scripts/verify_runtime_chain.sh",
    ):
        assert "prepare_instance_ownership_host_state_dir" in (
            REPO_ROOT / launcher
        ).read_text(encoding="utf-8")
    shared_root = Path(resolved[0])
    assert shared_root.stat().st_mode & 0o777 == 0o700
    dev_runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev"), shared_root
    )
    prod_runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"), shared_root
    )
    dev_vault = tmp_path / "vault"
    prod_overlap = dev_vault / "nested"
    prod_overlap.mkdir(parents=True)
    dev_runtime.bootstrap_env_binding(
        vault_root=dev_vault, watcher_vault_path=dev_vault
    )
    with pytest.raises(LedgerCollisionError):
        prod_runtime.bootstrap_env_binding(
            vault_root=prod_overlap, watcher_vault_path=prod_overlap
        )

    compose = _load_compose(REPO_ROOT / "docker-compose.yaml")
    for service_name in (
        "instance-state-init",
        "api",
        "worker",
        "watcher",
        "heimdal-capture-watch",
    ):
        ownership_mounts = [
            mount
            for mount in compose["services"][service_name]["volumes"]
            if isinstance(mount, dict) and mount.get("target") == "/app/instance-ownership"
        ]
        assert ownership_mounts == [
            {
                "type": "bind",
                "source": "${INSTANCE_OWNERSHIP_HOST_STATE_DIR:?absolute host-global state directory must be resolved by the launcher}",
                "target": "/app/instance-ownership",
                "bind": {"create_host_path": False},
            }
        ]


def test_root_host_state_prepare_preserves_runtime_owner_and_private_mode(
    tmp_path,
) -> None:
    """A root BWS caller may prepare host state owned by the container runtime."""

    runtime_uid = os.getuid()
    runtime_gid = os.getgid()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_id = fake_bin / "id"
    fake_id.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  -u) printf '0\\n' ;;\n"
        f"  -g) printf '{runtime_gid}\\n' ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_id.chmod(0o755)
    ownership = tmp_path / "runtime-owned-state"
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; prepare_instance_ownership_host_state_dir",
        ],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            "LOCAL_UID": str(runtime_uid),
            "LOCAL_GID": str(runtime_gid),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    metadata = ownership.stat()
    assert metadata.st_uid == runtime_uid
    assert metadata.st_gid == runtime_gid
    assert metadata.st_mode & 0o777 == 0o700


def test_host_state_prepare_rejects_mismatched_runtime_owner_before_chmod(
    tmp_path,
    request: pytest.FixtureRequest,
) -> None:
    test_root = runtime_reachable_test_root(tmp_path, request)
    ownership = test_root / "runtime-owned-state"
    ownership.mkdir(mode=0o711)
    ownership.chmod(0o711)
    before = ownership.stat()
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; prepare_instance_ownership_host_state_dir",
        ],
        env={
            **os.environ,
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            "LOCAL_UID": str(os.getuid() + 1),
            "LOCAL_GID": str(os.getgid() + 1),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    after = ownership.stat()
    if os.geteuid() == 0:
        assert result.returncode != 0
        assert "unexpected owner" in result.stderr
    else:
        assert result.returncode == 64
        assert "non-root host-state access must use the caller's runtime identity" in result.stderr
    assert after.st_uid == before.st_uid
    assert after.st_gid == before.st_gid
    assert after.st_mode & 0o777 == 0o711


@pytest.mark.parametrize(
    ("runtime_uid", "runtime_gid"),
    (("4294967295", "1001"), ("1000", "4294967296")),
)
def test_host_state_prepare_rejects_out_of_range_identity_before_creation(
    tmp_path,
    runtime_uid: str,
    runtime_gid: str,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_id = fake_bin / "id"
    fake_id.write_text(
        "#!/bin/sh\n"
        'case "$1" in -u|-g) printf "0\\n" ;; *) exit 2 ;; esac\n',
        encoding="utf-8",
    )
    fake_id.chmod(0o755)
    ownership = tmp_path / "missing" / "ownership"
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; prepare_instance_ownership_host_state_dir",
        ],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            "LOCAL_UID": runtime_uid,
            "LOCAL_GID": runtime_gid,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "runtime identity is out of range" in result.stderr
    assert not ownership.parent.exists()


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to establish runtime ownership")
def test_root_host_state_prepare_creates_missing_directory_for_runtime_owner(
    tmp_path,
    request: pytest.FixtureRequest,
) -> None:
    runtime_uid = 65534
    runtime_gid = 65534
    test_root = runtime_reachable_test_root(tmp_path, request)
    ownership = test_root / "new" / "ownership"
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; prepare_instance_ownership_host_state_dir",
        ],
        env={
            **os.environ,
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            "LOCAL_UID": str(runtime_uid),
            "LOCAL_GID": str(runtime_gid),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    for path in (test_root / "new", ownership):
        metadata = path.stat()
        assert metadata.st_uid == runtime_uid
        assert metadata.st_gid == runtime_gid
        assert metadata.st_mode & 0o777 == 0o700


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to establish foreign ownership")
def test_root_host_state_prepare_rejects_foreign_directory_without_chmod(
    tmp_path,
    request: pytest.FixtureRequest,
) -> None:
    runtime_uid = 65534
    runtime_gid = 65534
    foreign_uid = runtime_uid + 1
    foreign_gid = runtime_gid + 1
    test_root = runtime_reachable_test_root(tmp_path, request)
    ownership = test_root / "foreign-owned"
    ownership.mkdir(mode=0o711)
    os.chown(ownership, foreign_uid, foreign_gid)
    ownership.chmod(0o711)
    before = ownership.stat()
    resolver = REPO_ROOT / "scripts/lib/instance_ownership_host_state.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f"source '{resolver}'; prepare_instance_ownership_host_state_dir",
        ],
        env={
            **os.environ,
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            "LOCAL_UID": str(runtime_uid),
            "LOCAL_GID": str(runtime_gid),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    after = ownership.stat()
    assert result.returncode != 0
    assert "unexpected owner" in result.stderr
    assert after.st_uid == before.st_uid == foreign_uid
    assert after.st_gid == before.st_gid == foreign_gid
    assert after.st_mode & 0o777 == before.st_mode & 0o777 == 0o711


def test_runtime_preflight_rejects_missing_mounts_before_mutation(tmp_path) -> None:
    instance_state_root = tmp_path / "missing-instance-state"
    host_global_root = tmp_path / "missing-host-global"

    with pytest.raises(RegistryError, match="must already exist"):
        _preflight_runtime(
            channel="prod",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            consumer="api",
        )

    assert not instance_state_root.exists()
    assert not host_global_root.exists()


def test_registry_override_cannot_become_content_owned(tmp_path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    alias = tmp_path / "vault-alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(InstanceStatePreflightError, match="content root"):
        validate_registry_disjoint_from_content(root / "private" / "registry.md", [alias])

    safe = tmp_path / "instance-state" / "registry.md"
    validate_registry_disjoint_from_content(safe, [])
    with pytest.raises(InstanceStatePreflightError, match="content root"):
        validate_registry_disjoint_from_content(safe, [tmp_path])

    content_state = root / "private-state"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.instance.runtime",
            "preflight",
            "--channel",
            "dev",
            "--instance-state-root",
            str(content_state),
            "--host-global-root",
            str(tmp_path / "host-global"),
            "--consumer",
            "api",
        ],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "LLM_PROVIDER": "mock", "VAULT_ROOT": str(alias)},
    )
    assert result.returncode != 0
    assert "content root" in result.stderr
    assert not content_state.joinpath("agentic-pkm").exists()


def test_backup_create_requires_canonical_quiescence_authority(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=_current_registry_owners(runtime),
    )

    for name, candidate, receipt in (
        ("missing", None, owner_receipt),
        ("noncanonical", _durable_test_quiescence_proof(tmp_path, "prod"), None),
    ):
        backup_root = tmp_path / f"{name}-backup"
        with pytest.raises(
            InstanceStatePreflightError,
            match="canonical quiescence authority",
        ):
            InstanceStateBackup(layout, runtime.ledger).create(
                backup_root,
                quiescence_proof=candidate,
                owner_receipt_path=receipt,
            )
        assert not backup_root.exists()

    receipt = InstanceStateBackup(layout, runtime.ledger).create(
        tmp_path / "canonical-backup",
        quiescence_proof=proof,
        owner_receipt_path=owner_receipt,
    )
    assert receipt.manifest_path.is_file()


def test_backup_resolves_foreign_binding_ids_omitted_by_owner_producer(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    prod_root = tmp_path / "prod-vault"
    foreign_root = tmp_path / "dev-vault"
    prod_root.mkdir()
    foreign_root.mkdir()
    runtime.bootstrap_env_binding(
        vault_root=prod_root,
        watcher_vault_path=prod_root,
    )
    foreign_binding = "binding-foreign-nonlegacy"
    runtime.ledger.reserve(
        channel_id="dev",
        vault_binding_id=foreign_binding,
        root=foreign_root,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    runtime.ledger.activate(
        foreign_binding,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {"channel_id": "prod", "root": str(prod_root)},
            {"channel_id": "dev", "root": str(foreign_root)},
        ],
    )

    receipt = InstanceStateBackup(layout, runtime.ledger).create(
        tmp_path / "backup",
        quiescence_proof=proof,
        owner_receipt_path=owner_receipt,
    )

    assert receipt.manifest_path.is_file()
    backup_ledger = json.loads(
        (receipt.manifest_path.parent / "ownership-ledger.json").read_text(
            encoding="utf-8"
        )
    )
    assert foreign_binding in backup_ledger["leases"]


def test_restore_derives_key_identity_for_existing_v1_manifest(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    backup_root = tmp_path / "backup"
    proof, owner_receipt = _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=tmp_path / "missing-legacy.md",
    )
    manifest_path = backup_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "agentic-pkm.instance-state-backup.v1"
    expected_key_id = manifest.pop("ownership_key_id")
    expected_generation = manifest.pop("ownership_generation")
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    receipt = InstanceStateBackup(layout, runtime.ledger).restore(
        backup_root,
        quiescence_proof=proof,
        owner_receipt_path=owner_receipt,
    )

    assert receipt.ownership_key_id == expected_key_id
    assert receipt.ownership_generation == expected_generation


@pytest.mark.parametrize("omitted_field", ("ownership_key_id", "ownership_generation"))
def test_restore_rejects_partial_key_identity_in_v1_manifest(
    tmp_path,
    omitted_field,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    backup_root = tmp_path / "backup"
    proof, owner_receipt = _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=tmp_path / "missing-legacy.md",
    )
    manifest_path = backup_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop(omitted_field)
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(
        InstanceStatePreflightError,
        match="backup key identity is inconsistent",
    ):
        InstanceStateBackup(layout, runtime.ledger).restore(
            backup_root,
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )


@pytest.mark.parametrize("writer_kind", ("key-rotation", "registry-mutation"))
def test_backup_capture_blocks_concurrent_writer_until_generation_is_captured(
    tmp_path,
    monkeypatch,
    writer_kind,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=_current_registry_owners(runtime),
    )
    initial = runtime.ledger.require_existing()
    initial_registry = runtime.registry.load()
    second_root = tmp_path / "second-vault"
    second_root.mkdir()
    second_binding = "binding-concurrent-mutation"
    backup_root = tmp_path / "backup"
    capture_reached = threading.Event()
    allow_capture = threading.Event()
    writer_started = threading.Event()
    writer_done = threading.Event()
    backup_errors: list[BaseException] = []
    writer_errors: list[BaseException] = []
    original_read_bytes = Path.read_bytes
    capture_path = (
        runtime.ledger.path
        if writer_kind == "key-rotation"
        else runtime.layout.registry_path
    )

    def pause_first_generation_capture(path: Path) -> bytes:
        if path == capture_path and not capture_reached.is_set():
            capture_reached.set()
            if not allow_capture.wait(timeout=5):
                raise AssertionError("timed out waiting to release backup capture")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", pause_first_generation_capture)

    def create_backup() -> None:
        try:
            InstanceStateBackup(layout, runtime.ledger).create(
                backup_root,
                quiescence_proof=proof,
                owner_receipt_path=owner_receipt,
            )
        except BaseException as exc:
            backup_errors.append(exc)

    def mutate_state() -> None:
        writer_started.set()
        try:
            if writer_kind == "key-rotation":
                runtime.rotate_ledger_key(
                    quiescence_proof=proof,
                    legacy_owner_inventory_path=owner_receipt,
                )
            else:
                runtime.registry.register(
                    VaultRegistration(
                        vault_binding_id=second_binding,
                        ref=f"path:{second_root}",
                        path=str(second_root.resolve()),
                    ),
                    expected_revision=initial_registry.revision,
                    _capability=STORAGE_MUTATION_CAPABILITY,
                )
        except BaseException as exc:
            writer_errors.append(exc)
        finally:
            writer_done.set()

    backup_thread = threading.Thread(target=create_backup)
    writer_thread = threading.Thread(target=mutate_state)
    backup_thread.start()
    assert capture_reached.wait(timeout=5)
    writer_thread.start()
    assert writer_started.wait(timeout=5)
    writer_blocked = not writer_done.wait(timeout=1)
    allow_capture.set()
    backup_thread.join(timeout=5)
    writer_thread.join(timeout=5)

    assert writer_blocked
    assert not backup_thread.is_alive()
    assert not writer_thread.is_alive()
    assert backup_errors == []
    assert writer_errors == []
    if writer_kind == "key-rotation":
        manifest = json.loads((backup_root / "manifest.json").read_text(encoding="utf-8"))
        backup_key = json.loads(
            (backup_root / "ownership-key.json").read_text(encoding="utf-8")
        )
        backup_ledger = json.loads(
            (backup_root / "ownership-ledger.json").read_text(encoding="utf-8")
        )
        assert manifest["ownership_key_id"] == initial.key_id == backup_key["key_id"]
        assert (
            manifest["ownership_generation"]
            == initial.generation
            == backup_key["generation"]
        )
        assert backup_ledger["key_id"] == initial.key_id
        assert backup_ledger["generation"] == initial.generation
    else:
        backup_registry = VaultRegistryStore(backup_root / "vault-registry.md").load()
        assert second_binding not in backup_registry.registrations
        assert second_binding in runtime.registry.load().registrations


def test_backup_rejects_registry_ledger_divergence_bidirectionally(tmp_path) -> None:
    for divergence in ("registration-without-lease", "lease-without-registration"):
        case_root = tmp_path / divergence
        layout = InstanceStateLayout.for_channel(case_root / "prod-state", "prod")
        runtime = InstanceRegistryRuntime.for_paths(layout, case_root / "host-global")
        root = case_root / "vault"
        root.mkdir(parents=True)
        runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
        second_root = case_root / "second-vault"
        second_root.mkdir()
        second_binding = f"binding-{divergence}"
        if divergence == "registration-without-lease":
            current = runtime.registry.load()
            runtime.registry.register(
                VaultRegistration(
                    vault_binding_id=second_binding,
                    ref=f"path:{second_root}",
                    path=str(second_root.resolve()),
                ),
                expected_revision=current.revision,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
        else:
            runtime.ledger.reserve(
                channel_id="prod",
                vault_binding_id=second_binding,
                root=second_root,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            runtime.ledger.activate(
                second_binding,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
        proof, owner_receipt = _canonical_test_quiescence_authority(
            layout=layout,
            host_global_root=runtime.ledger.root,
            legacy_path=case_root / "missing-legacy.md",
            owners=_current_registry_owners(runtime),
        )
        rejected_backup = case_root / "rejected-backup"
        with pytest.raises(
            InstanceStatePreflightError,
            match="registry/ledger consistency",
        ):
            InstanceStateBackup(layout, runtime.ledger).create(
                rejected_backup,
                quiescence_proof=proof,
                owner_receipt_path=owner_receipt,
            )
        assert not rejected_backup.exists()

        valid_root = case_root / "valid"
        valid_layout = InstanceStateLayout.for_channel(
            valid_root / "prod-state",
            "prod",
        )
        valid_runtime = InstanceRegistryRuntime.for_paths(
            valid_layout,
            valid_root / "host-global",
        )
        valid_vault = valid_root / "vault"
        valid_vault.mkdir(parents=True)
        valid_runtime.bootstrap_env_binding(
            vault_root=valid_vault,
            watcher_vault_path=valid_vault,
        )
        backup_root = valid_root / "backup"
        valid_proof, valid_owner_receipt = _create_canonical_backup(
            runtime=valid_runtime,
            backup_root=backup_root,
            legacy_path=valid_root / "missing-legacy.md",
        )
        tampered_root = valid_root / "tampered-vault"
        tampered_root.mkdir()
        if divergence == "registration-without-lease":
            backup_registry = VaultRegistryStore(backup_root / "vault-registry.md")
            backup_snapshot = backup_registry.load()
            backup_registry.register(
                VaultRegistration(
                    vault_binding_id=second_binding,
                    ref=f"path:{tampered_root}",
                    path=str(tampered_root.resolve()),
                ),
                expected_revision=backup_snapshot.revision,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
        else:
            backup_ledger = InstanceRegistryRuntime.for_paths(
                InstanceStateLayout.for_channel(
                    backup_root / "scratch-state",
                    "prod",
                ),
                backup_root,
            ).ledger
            backup_ledger.reserve(
                channel_id="prod",
                vault_binding_id=second_binding,
                root=tampered_root,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            backup_ledger.activate(
                second_binding,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
        _refresh_backup_checksums(backup_root)
        protected_roots = (valid_layout.root, valid_runtime.ledger.root)
        before = {
            path.relative_to(valid_root): path.read_bytes()
            for protected_root in protected_roots
            for path in protected_root.rglob("*")
            if path.is_file()
        }

        with pytest.raises(
            InstanceStatePreflightError,
            match="registry/ledger consistency",
        ):
            InstanceStateBackup(valid_layout, valid_runtime.ledger).restore(
                backup_root,
                quiescence_proof=valid_proof,
                owner_receipt_path=valid_owner_receipt,
            )

        assert {
            path.relative_to(valid_root): path.read_bytes()
            for protected_root in protected_roots
            for path in protected_root.rglob("*")
            if path.is_file()
        } == before

    for divergence in (
        "cross-channel-corrupt-live",
        "cross-channel-orphan-live",
        "cross-channel-wrong-binding",
        "cross-channel-corrupt-tombstone",
        "cross-channel-corrupt-lineage",
        "cross-channel-self-lineage",
        "cross-channel-blank-lineage-id",
        "cross-channel-nonstring-lineage-id",
    ):
        case_root = tmp_path / divergence
        layout = InstanceStateLayout.for_channel(case_root / "prod-state", "prod")
        runtime = InstanceRegistryRuntime.for_paths(layout, case_root / "host-global")
        prod_root = case_root / "prod-vault"
        foreign_root = case_root / "foreign-vault"
        prod_root.mkdir(parents=True)
        foreign_root.mkdir()
        runtime.bootstrap_env_binding(
            vault_root=prod_root,
            watcher_vault_path=prod_root,
        )
        foreign_binding = f"binding-{divergence}"
        runtime.ledger.reserve(
            channel_id="dev",
            vault_binding_id=foreign_binding,
            root=foreign_root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        runtime.ledger.activate(
            foreign_binding,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        live_channel = "dev"
        live_binding = foreign_binding
        if divergence.endswith("tombstone") or "lineage" in divergence:
            destination_binding = f"destination-{divergence}"
            runtime.ledger.begin_transfer(
                source_binding_id=foreign_binding,
                destination_channel_id="test",
                destination_binding_id=destination_binding,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            runtime.ledger.activate_transfer(
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            live_channel = "test"
            live_binding = destination_binding
        if divergence == "cross-channel-self-lineage":
            final_binding = f"final-{divergence}"
            runtime.ledger.begin_transfer(
                source_binding_id=destination_binding,
                destination_channel_id="native",
                destination_binding_id=final_binding,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            runtime.ledger.activate_transfer(
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            live_channel = "native"
            live_binding = final_binding

        complete_owners = _current_registry_owners(runtime) + [
            {
                "channel_id": live_channel,
                "vault_binding_id": live_binding,
                "root": str(foreign_root.resolve()),
            }
        ]
        if divergence == "cross-channel-orphan-live":
            authority_owners = _current_registry_owners(runtime)
        elif divergence == "cross-channel-wrong-binding":
            authority_owners = [
                *complete_owners[:-1],
                complete_owners[-1]
                | {"vault_binding_id": f"wrong-{live_binding}"},
            ]
        else:
            authority_owners = complete_owners
        proof, owner_receipt = _canonical_test_quiescence_authority(
            layout=layout,
            host_global_root=runtime.ledger.root,
            legacy_path=case_root / "missing-legacy.md",
            owners=authority_owners,
        )
        ledger_payload = json.loads(
            runtime.ledger.path.read_text(encoding="utf-8")
        )
        if divergence == "cross-channel-corrupt-live":
            ledger_payload["leases"][foreign_binding]["root_fingerprint"] = "0" * 64
        elif divergence == "cross-channel-corrupt-tombstone":
            ledger_payload["tombstones"][foreign_binding]["root_fingerprint"] = "0" * 64
        elif divergence == "cross-channel-corrupt-lineage":
            ledger_payload["transfer_lineage"][0]["root_fingerprint"] = "0" * 64
        elif divergence == "cross-channel-self-lineage":
            ledger_payload["transfer_lineage"][0] |= {
                "source_channel_id": "test",
                "source_binding_id": destination_binding,
                "destination_channel_id": "test",
                "destination_binding_id": destination_binding,
            }
        elif divergence == "cross-channel-blank-lineage-id":
            ledger_payload["transfer_lineage"][0]["transfer_id"] = "   "
        elif divergence == "cross-channel-nonstring-lineage-id":
            ledger_payload["transfer_lineage"][0]["transfer_id"] = 7
        runtime.ledger.path.write_text(
            json.dumps(ledger_payload),
            encoding="utf-8",
        )

        with pytest.raises(
            InstanceStatePreflightError,
            match="registry/ledger consistency",
        ):
            InstanceStateBackup(layout, runtime.ledger).create(
                case_root / "rejected-backup",
                quiescence_proof=proof,
                owner_receipt_path=owner_receipt,
            )
        assert not (case_root / "rejected-backup").exists()

        restore_root = tmp_path / f"{divergence}-restore"
        restore_layout = InstanceStateLayout.for_channel(
            restore_root / "prod-state",
            "prod",
        )
        restore_runtime = InstanceRegistryRuntime.for_paths(
            restore_layout,
            restore_root / "host-global",
        )
        restore_prod_root = restore_root / "prod-vault"
        restore_foreign_root = restore_root / "foreign-vault"
        restore_prod_root.mkdir(parents=True)
        restore_foreign_root.mkdir()
        restore_runtime.bootstrap_env_binding(
            vault_root=restore_prod_root,
            watcher_vault_path=restore_prod_root,
        )
        restore_foreign_binding = f"restore-{foreign_binding}"
        restore_runtime.ledger.reserve(
            channel_id="dev",
            vault_binding_id=restore_foreign_binding,
            root=restore_foreign_root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        restore_runtime.ledger.activate(
            restore_foreign_binding,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        restore_live_channel = "dev"
        restore_live_binding = restore_foreign_binding
        if divergence.endswith("tombstone") or "lineage" in divergence:
            restore_destination = f"restore-destination-{divergence}"
            restore_runtime.ledger.begin_transfer(
                source_binding_id=restore_foreign_binding,
                destination_channel_id="test",
                destination_binding_id=restore_destination,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            restore_runtime.ledger.activate_transfer(
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            restore_live_channel = "test"
            restore_live_binding = restore_destination
        if divergence == "cross-channel-self-lineage":
            restore_final = f"restore-final-{divergence}"
            restore_runtime.ledger.begin_transfer(
                source_binding_id=restore_destination,
                destination_channel_id="native",
                destination_binding_id=restore_final,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            restore_runtime.ledger.activate_transfer(
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            restore_live_channel = "native"
            restore_live_binding = restore_final
        restore_complete_owners = _current_registry_owners(restore_runtime) + [
            {
                "channel_id": restore_live_channel,
                "vault_binding_id": restore_live_binding,
                "root": str(restore_foreign_root.resolve()),
            }
        ]
        backup_root = restore_root / "backup"
        restore_proof, restore_owner_receipt = _canonical_test_quiescence_authority(
            layout=restore_layout,
            host_global_root=restore_runtime.ledger.root,
            legacy_path=restore_root / "missing-legacy.md",
            owners=restore_complete_owners,
        )
        InstanceStateBackup(
            restore_layout,
            restore_runtime.ledger,
        ).create(
            backup_root,
            quiescence_proof=restore_proof,
            owner_receipt_path=restore_owner_receipt,
        )
        backup_ledger_payload = json.loads(
            (backup_root / "ownership-ledger.json").read_text(encoding="utf-8")
        )
        if divergence == "cross-channel-corrupt-live":
            backup_ledger_payload["leases"][restore_foreign_binding][
                "root_fingerprint"
            ] = "0" * 64
        elif divergence in {
            "cross-channel-orphan-live",
            "cross-channel-wrong-binding",
        }:
            _clear_test_deployment_authority(
                layout=restore_layout,
                host_global_root=restore_runtime.ledger.root,
            )
            restore_authority_owners = _current_registry_owners(restore_runtime)
            if divergence == "cross-channel-wrong-binding":
                restore_authority_owners += [
                    restore_complete_owners[-1]
                    | {"vault_binding_id": f"wrong-{restore_live_binding}"}
                ]
            restore_proof, restore_owner_receipt = _canonical_test_quiescence_authority(
                layout=restore_layout,
                host_global_root=restore_runtime.ledger.root,
                legacy_path=restore_root / "missing-legacy.md",
                owners=restore_authority_owners,
            )
        elif divergence == "cross-channel-corrupt-tombstone":
            backup_ledger_payload["tombstones"][restore_foreign_binding][
                "root_fingerprint"
            ] = "0" * 64
        elif divergence == "cross-channel-corrupt-lineage":
            backup_ledger_payload["transfer_lineage"][0][
                "root_fingerprint"
            ] = "0" * 64
        elif divergence == "cross-channel-self-lineage":
            backup_ledger_payload["transfer_lineage"][0] |= {
                "source_channel_id": "test",
                "source_binding_id": restore_destination,
                "destination_channel_id": "test",
                "destination_binding_id": restore_destination,
            }
        elif divergence == "cross-channel-blank-lineage-id":
            backup_ledger_payload["transfer_lineage"][0]["transfer_id"] = "   "
        elif divergence == "cross-channel-nonstring-lineage-id":
            backup_ledger_payload["transfer_lineage"][0]["transfer_id"] = 7
        (backup_root / "ownership-ledger.json").write_text(
            json.dumps(backup_ledger_payload),
            encoding="utf-8",
        )
        _refresh_backup_checksums(backup_root)
        before = {
            path.relative_to(restore_root): path.read_bytes()
            for protected_root in (restore_layout.root, restore_runtime.ledger.root)
            for path in protected_root.rglob("*")
            if path.is_file()
        }
        with pytest.raises(
            InstanceStatePreflightError,
            match="registry/ledger consistency",
        ):
            InstanceStateBackup(
                restore_layout,
                restore_runtime.ledger,
            ).restore(
                backup_root,
                quiescence_proof=restore_proof,
                owner_receipt_path=restore_owner_receipt,
            )
        assert {
            path.relative_to(restore_root): path.read_bytes()
            for protected_root in (restore_layout.root, restore_runtime.ledger.root)
            for path in protected_root.rglob("*")
            if path.is_file()
        } == before


@pytest.mark.parametrize("key_failure", ["missing", "mismatched"])
def test_prod_volume_loss_requires_fenced_rekey_and_ledger_reconstruction(
    tmp_path,
    key_failure,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    backup_root = tmp_path / "backup"
    proof, owner_receipt = _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=tmp_path / "missing-legacy.md",
    )
    if key_failure == "missing":
        (backup_root / "ownership-key.json").unlink()
    else:
        foreign = InstanceRegistryRuntime.for_paths(
            InstanceStateLayout.for_channel(tmp_path / "foreign-state", "prod"),
            tmp_path / "foreign-host-global",
        )
        foreign.ledger.load()
        (backup_root / "ownership-key.json").write_bytes(
            foreign.ledger.key_path.read_bytes()
        )
        os.chmod(backup_root / "ownership-key.json", 0o600)
        _refresh_backup_checksums(backup_root)

    for path in layout.root.iterdir():
        if path.is_file():
            path.unlink()
    runtime.ledger.path.unlink()
    runtime.ledger.key_path.unlink()

    with pytest.raises(
        (InstanceStatePreflightError, LedgerError),
        match="re-key and ledger reconstruction",
    ):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=layout.root.parent,
            host_global_root=runtime.ledger.root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=owner_receipt,
            backup_root=tmp_path / "new-backup",
            restore_root=backup_root,
            quiescence_proof=proof,
        )

    assert _deployment_fence_path(runtime.ledger.root, "prod").is_file()
    assert _deployment_lease_path(runtime.ledger.root).is_file()
    assert not layout.registry_path.exists()
    assert not runtime.ledger.path.exists()
    assert not runtime.ledger.key_path.exists()
    with pytest.raises(RegistryError, match="host-global deployment lease"):
        _preflight_runtime(
            channel="prod",
            instance_state_root=layout.root.parent,
            host_global_root=runtime.ledger.root,
            consumer="api",
        )


def test_prod_volume_loss_restore_verifies_key_identity_before_api_or_worker_start(
    tmp_path,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    backup_root = tmp_path / "backup"
    proof, owner_receipt = _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=tmp_path / "missing-legacy.md",
    )
    expected_key = json.loads(
        (backup_root / "ownership-key.json").read_text(encoding="utf-8")
    )
    foreign = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "foreign-state", "prod"),
        tmp_path / "foreign-host-global",
    )
    foreign.ledger.load()
    (backup_root / "ownership-key.json").write_bytes(foreign.ledger.key_path.read_bytes())
    os.chmod(backup_root / "ownership-key.json", 0o600)
    _refresh_backup_checksums(backup_root)
    protected_roots = (layout.root, runtime.ledger.root)
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    }

    with pytest.raises(
        InstanceStatePreflightError,
        match="re-key and ledger reconstruction",
    ):
        InstanceStateBackup(layout, runtime.ledger).restore(
            backup_root,
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )

    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    } == before
    deploy = (REPO_ROOT / "scripts/deploy_channel.sh").read_text(encoding="utf-8")
    start = (REPO_ROOT / "scripts/start_full_system.sh").read_text(encoding="utf-8")
    assert deploy.index("preflight_instance_state_deployment_legacy_settings") < deploy.index(
        'mkdir -p "$(dirname "${pin_file}")"'
    )
    assert deploy.index("prepare_instance_state_deployment compose") < deploy.index(
        'run_postmutation_gate "service recreate/liveness gate failed"'
    )
    selector = "${PKM_ENVIRONMENT:-${ENVIRONMENT:-${CHANNEL:-${PKM_CHANNEL:-dev}}}}"
    assert start.index('source "scripts/lib/instance_state_deployment.sh"') < start.index(
        "_pkm_resolved_channel="
    )
    preflight_marker = (
        '\n    preflight_instance_state_deployment_legacy_settings \\\n'
        '      "${_pkm_resolved_channel}" "${_pkm_deploy_pin_file}"'
    )
    preflight_position = start.index(preflight_marker)
    assert preflight_position < start.index(
        "\nrun_preflight\nensure_prod_instance_state_volume"
    )
    assert (
        '  *)\n    preflight_instance_state_deployment_legacy_settings "${_pkm_resolved_channel}"'
        in start
    )
    assert start.index('load_env_defaults_file "${_pkm_deploy_pin_file}"') > preflight_position
    assert preflight_position < start.index("\nunset _pkm_deploy_pin_file")
    for mutation_marker in (
        'mkdir -p "$ROOT/tmp"',
        "prepare_instance_ownership_host_state_dir",
        "scripts/start_builderops_services.sh",
        'flight_recorder_log_path="$ROOT/tmp/',
        "runtime_env_path=",
    ):
        assert preflight_position < start.index(mutation_marker)
    assert f'_pkm_resolved_channel="{selector}"' in start
    assert preflight_marker in start
    assert 'prepare_instance_state_deployment run_docker_compose "${_pkm_resolved_channel}"' in start
    database_precondition = start.index(
        "start_database_before_instance_state_deployment()"
    )
    assert database_precondition < start.index(
        "prepare_instance_state_deployment run_docker_compose"
    )
    assert "run_docker_compose up -d db" in start
    assert "pg_isready" in start
    for selector_name in ("ENVIRONMENT", "CHANNEL", "PKM_CHANNEL"):
        assert f"${{{selector_name}:-" in selector
    assert "unset _pkm_resolved_channel" not in start
    assert start.index("prepare_instance_state_deployment run_docker_compose") < start.index(
        'start_startup_watchdog "$STARTUP_TIMEOUT_SECONDS"'
    )
    assert expected_key["key_id"] != json.loads(
        (backup_root / "ownership-key.json").read_text(encoding="utf-8")
    )["key_id"]


def test_start_full_system_starts_database_before_instance_state_deployment(tmp_path) -> None:
    start = (REPO_ROOT / "scripts/start_full_system.sh").read_text(encoding="utf-8")

    database_precondition = start.index(
        "start_database_before_instance_state_deployment()"
    )
    fence_call = start.index(
        'prepare_instance_state_deployment run_docker_compose "${_pkm_resolved_channel}"'
    )

    assert database_precondition < fence_call
    assert "check_compose_port_conflicts db" in start
    assert "run_docker_compose up -d db" in start
    assert "pg_isready" in start

    caller_start = start.index(
        "\nif start_database_before_instance_state_deployment; then"
    )
    caller_end = start.index("\nstart_startup_watchdog", caller_start)
    caller_body = start[caller_start:caller_end]
    trace_path = tmp_path / "trace.log"
    harness = f"""
set -eu
TRACE={trace_path!s}
_pkm_resolved_channel=test
STARTUP_TIMEOUT_SECONDS=1
run_preflight() {{ :; }}
ensure_prod_instance_state_volume() {{ :; }}
start_database_before_instance_state_deployment() {{ printf 'database-precondition\\n' >> "$TRACE"; }}
prepare_instance_state_deployment() {{ printf 'mvr05-fence\\n' >> "$TRACE"; }}
start_startup_watchdog() {{ :; }}
{caller_body}
"""
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert trace_path.read_text(encoding="utf-8").splitlines() == [
        "database-precondition",
        "mvr05-fence",
    ]


@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("ready", None),
        ("start-failure", "instance_state_database_start_failed"),
        ("not-ready", "instance_state_database_not_ready"),
    ),
)
def test_start_full_system_database_precondition_executes_and_fails_closed(
    tmp_path, mode: str, expected_reason: str | None
) -> None:
    """Exercise the extracted precondition seam, including failure propagation."""

    start = (REPO_ROOT / "scripts/start_full_system.sh").read_text(encoding="utf-8")
    function_start = start.index("start_database_before_instance_state_deployment() {")
    function_end = start.index("\n}\n\nrun_preflight", function_start) + 2
    function_body = start[function_start:function_end]
    trace_path = tmp_path / "trace.log"
    harness = f"""
set -u
TRACE={trace_path!s}
MODE={mode!s}
POSTGRES_USER=app
POSTGRES_DB=app_test
POSTGRES_HEALTHCHECK_HOST=localhost
write_startup_status() {{ printf 'status %s %s\\n' "$1" "$2" >> "$TRACE"; }}
check_compose_port_conflicts() {{ printf 'conflicts %s\\n' "$*" >> "$TRACE"; }}
run_docker_compose() {{
  printf 'compose %s\\n' "$*" >> "$TRACE"
  case "$MODE:$*" in
    "start-failure:up -d db") return 1 ;;
    "not-ready:exec -T db"*) return 1 ;;
  esac
  return 0
}}
sleep() {{ :; }}
{function_body}
start_database_before_instance_state_deployment
"""
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    trace = trace_path.read_text(encoding="utf-8")

    if expected_reason is None:
        assert result.returncode == 0, result.stderr
        assert trace.index("conflicts db") < trace.index("compose up -d db")
        assert "compose exec -T db" in trace
        assert "status" not in trace
    else:
        assert result.returncode != 0
        assert f"status 0 {expected_reason}" in trace
        if mode == "start-failure":
            assert "compose exec -T db" not in trace
        else:
            assert "compose up -d db" in trace
            assert "compose exec -T db" in trace


def test_prod_instance_state_and_ledger_survive_volume_loss_with_verified_restore(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    prod = _load_compose(repo_root / "docker-compose.prod.yml")
    assert prod["volumes"]["instance-state"] == {
        "external": True,
        "name": "pkm-prod_instance-state",
    }
    for producer in ("scripts/deploy_channel.sh", "scripts/start_full_system.sh"):
        text = (repo_root / producer).read_text(encoding="utf-8")
        assert "ensure_prod_instance_state_volume" in text
        assert "docker volume create" in text

    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=root,
        watcher_vault_path=root,
    )
    runtime.registry.set_extension_state(
        principal_state={"operator": "local"},
        background_state={"mode": "compatibility"},
        runtime_floors={"registry": "01b"},
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    # MVR-02 (#3856): the explicit instance default is a first-class registry
    # field now, so volume loss + verified restore must bring it back too — not
    # just the 01B mechanical extension state.
    runtime.registry.set_instance_default(
        registration.vault_binding_id,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    _create_canonical_backup(
        runtime=runtime,
        backup_root=tmp_path / "backup",
        legacy_path=tmp_path / "missing-legacy.md",
    )
    expected = json.loads(
        (tmp_path / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    assert {
        "vault-registry.md.last-good",
        "vault-registry.md.last-good.sha256",
    } <= expected["checksums"].keys()

    _clear_test_deployment_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
    )
    for path in layout.root.iterdir():
        if path.is_file():
            path.unlink()
    for path in runtime.ledger.root.iterdir():
        if path.is_file():
            path.unlink()
    stale_final = layout.root / "legacy-final-export.md"
    stale_checksum = layout.root / "legacy-final-export.md.sha256"
    stale_final.write_text("stale", encoding="utf-8")
    stale_checksum.write_text("stale", encoding="ascii")
    os.chmod(stale_final, 0o600)
    os.chmod(stale_checksum, 0o600)
    restore_proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(root),
            }
        ],
    )
    restored = InstanceStateBackup(layout, runtime.ledger).restore(
        tmp_path / "backup",
        quiescence_proof=restore_proof,
        owner_receipt_path=owner_receipt,
    )
    assert restored.registry_checksum == expected["registry_checksum"]
    restored_snapshot = runtime.registry.load()
    assert restored_snapshot.extensions["runtimeFloors"] == {"registry": "01b"}
    assert restored_snapshot.default_vault_binding_id == registration.vault_binding_id
    assert restored_snapshot.default_vault_provenance == "explicit_default_command"
    assert runtime.ledger.load().leases
    assert not stale_final.exists()
    assert not stale_checksum.exists()

    layout.registry_path.unlink()
    assert runtime.registry.load().default_vault_binding_id == (
        registration.vault_binding_id
    )
    layout.registry_path.write_bytes(b"torn registry write")
    os.chmod(layout.registry_path, 0o600)
    recovered_snapshot = runtime.registry.load()
    assert recovered_snapshot.extensions["runtimeFloors"] == {"registry": "01b"}
    assert recovered_snapshot.default_vault_binding_id == registration.vault_binding_id

    (tmp_path / "backup" / "ownership-key.json").unlink()
    with pytest.raises(InstanceStatePreflightError, match="complete ledger/key"):
        InstanceStateBackup(layout, runtime.ledger).restore(
            tmp_path / "backup",
            quiescence_proof=restore_proof,
            owner_receipt_path=owner_receipt,
        )


def test_restore_rebuilds_binding_effect_lease_state_from_restored_registry(tmp_path) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=root,
        watcher_vault_path=root,
    )
    backup_root = tmp_path / "backup"
    legacy_path = tmp_path / "missing-legacy.md"
    _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=legacy_path,
    )
    _clear_test_deployment_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
    )

    state_root = layout.root / "binding-effect-leases"
    manager = BindingEffectLeaseManager(
        registry_store=runtime.registry,
        ownership_ledger=runtime.ledger,
        state_root=state_root,
        capability=STORAGE_MUTATION_CAPABILITY,
        poll_interval=0.005,
    )
    with manager.shared_effect(
        registration.vault_binding_id,
        channel_id="prod",
        root=root,
        timeout=1,
    ):
        pass
    assert manager.persisted_state(registration.vault_binding_id)["generation"] == 2

    restore_proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=legacy_path,
        owners=_current_registry_owners(runtime),
    )
    InstanceStateBackup(layout, runtime.ledger).restore(
        backup_root,
        quiescence_proof=restore_proof,
        owner_receipt_path=owner_receipt,
    )

    assert not state_root.exists()
    observation = manager.observe(registration.vault_binding_id)
    assert observation.generation == 0
    with manager.shared_effect(
        registration.vault_binding_id,
        channel_id="prod",
        root=root,
        timeout=1,
    ):
        assert manager.observe(registration.vault_binding_id).shared_count == 1


@pytest.mark.parametrize(
    "lease_kind",
    [
        "arbitrary",
        "copied",
        "missing-fence",
        "wrong-fence-nonce",
        "changed-inventory",
        "changed-owner-receipt",
        "wrong-controller",
    ],
)
def test_prod_restore_rejects_noncanonical_quiescence_authority_without_mutation(
    tmp_path,
    lease_kind,
) -> None:
    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=root,
        watcher_vault_path=root,
    )
    backup_root = tmp_path / "backup"
    _create_canonical_backup(
        runtime=runtime,
        backup_root=backup_root,
        legacy_path=tmp_path / "missing-legacy.md",
    )
    _clear_test_deployment_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
    )
    runtime.registry.set_extension_state(
        principal_state={"operator": "changed"},
        background_state={"mode": "changed"},
        runtime_floors={"registry": "changed"},
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    owner_receipt = None
    if lease_kind == "arbitrary":
        proof = _durable_test_quiescence_proof(tmp_path, "prod")
    else:
        _begin_instance_state_deployment(
            channel="prod",
            instance_state_root=layout.root.parent,
            host_global_root=runtime.ledger.root,
            legacy_path=tmp_path / "missing-legacy.md",
            controller_pid=os.getpid(),
            controller_start_token="linux:" + "0" * 64,
        )
        proof = _prove_empty_quiescence(
            channel="prod",
            host_global_root=runtime.ledger.root,
        )
        owner_inventory = runtime.ledger.root / "legacy-owner-inventory.json"
        owner_inventory.write_text(
            json.dumps(
                _legacy_owner_inventory_payload(
                    [
                        {
                            "channel_id": "prod",
                            "vault_binding_id": registration.vault_binding_id,
                            "root": str(root),
                        }
                    ]
                )
            ),
            encoding="utf-8",
        )
        os.chmod(owner_inventory, 0o600)
        proof = _bind_legacy_owner_inventory_to_proof(
            inventory_path=owner_inventory,
            quiescence_proof=proof,
            channel="prod",
            host_global_root=runtime.ledger.root,
        )
        owner_receipt = owner_inventory
        if lease_kind == "copied":
            copied_root = tmp_path / "copied-authority"
            copied_root.mkdir(mode=0o700)
            copied_lease = copied_root / "deployment-host-global-lease.json"
            assert proof.lease_path is not None
            copied_lease.write_bytes(proof.lease_path.read_bytes())
            os.chmod(copied_lease, 0o600)
            proof = replace(proof, lease_path=copied_lease)
        elif lease_kind == "missing-fence":
            _deployment_fence_path(runtime.ledger.root, "prod").unlink()
        elif lease_kind == "wrong-fence-nonce":
            fence_path = _deployment_fence_path(runtime.ledger.root, "prod")
            fence = json.loads(fence_path.read_text(encoding="utf-8"))
            fence["deployment_nonce"] = "wrong-nonce"
            fence_path.write_text(json.dumps(fence), encoding="utf-8")
            os.chmod(fence_path, 0o600)
        elif lease_kind == "changed-inventory":
            inventory_path = runtime.ledger.root / "deployment-quiescence-inventory.json"
            inventory_path.write_bytes(inventory_path.read_bytes() + b"\n")
            os.chmod(inventory_path, 0o600)
        elif lease_kind == "changed-owner-receipt":
            owner_payload = json.loads(owner_inventory.read_text(encoding="utf-8"))
            owner_payload["writers_drained"] = False
            owner_inventory.write_text(json.dumps(owner_payload), encoding="utf-8")
            os.chmod(owner_inventory, 0o600)
        elif lease_kind == "wrong-controller":
            proof = replace(proof, controller_pid=os.getpid() + 1)

    protected_roots = (layout.root, runtime.ledger.root)
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    }
    revision_before = runtime.registry.load().revision
    generation_before = runtime.ledger.load().generation

    with pytest.raises(InstanceStatePreflightError, match="canonical quiescence authority"):
        InstanceStateBackup(layout, runtime.ledger).restore(
            backup_root,
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )

    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for protected_root in protected_roots
        for path in protected_root.rglob("*")
        if path.is_file()
    } == before
    assert runtime.registry.load().revision == revision_before
    assert runtime.ledger.load().generation == generation_before


def test_prod_restore_rejects_foreign_channel_before_writing_target_state(tmp_path) -> None:
    source_layout = InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev")
    source_runtime = InstanceRegistryRuntime.for_paths(
        source_layout,
        tmp_path / "dev-host-global",
    )
    source_root = tmp_path / "dev-vault"
    source_root.mkdir()
    source_runtime.bootstrap_env_binding(
        vault_root=source_root,
        watcher_vault_path=source_root,
    )
    _create_canonical_backup(
        runtime=source_runtime,
        backup_root=tmp_path / "dev-backup",
        legacy_path=tmp_path / "missing-dev-legacy.md",
    )

    target_layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    target_runtime = InstanceRegistryRuntime.for_paths(
        target_layout,
        tmp_path / "prod-host-global",
    )
    target_root = tmp_path / "prod-vault"
    target_root.mkdir()
    target_registration = target_runtime.bootstrap_env_binding(
        vault_root=target_root,
        watcher_vault_path=target_root,
    )
    target_runtime.registry.set_extension_state(
        principal_state={"operator": "prod"},
        background_state={"mode": "prod"},
        runtime_floors={"registry": "prod"},
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=target_layout,
        host_global_root=target_runtime.ledger.root,
        legacy_path=tmp_path / "missing-prod-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": target_registration.vault_binding_id,
                "root": str(target_root),
            }
        ],
    )
    target_roots = (target_layout.root, target_runtime.ledger.root)
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for root in target_roots
        for path in root.iterdir()
        if path.is_file()
    }
    with pytest.raises(InstanceStatePreflightError, match="channel_id"):
        InstanceStateBackup(target_layout, target_runtime.ledger).restore(
            tmp_path / "dev-backup",
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )

    after = {
        path.relative_to(tmp_path): path.read_bytes()
        for root in target_roots
        for path in root.iterdir()
        if path.is_file()
    }
    assert after == before


def _run_fenced_deployment(
    *,
    channel: str,
    instance_state_root: Path,
    host_global_root: Path,
    legacy_path: Path,
    inventory_payload: dict[str, object],
    backup_root: Path,
) -> dict[str, object]:
    """Run one complete begin -> prove -> finish deployment on the production path."""

    _begin_instance_state_deployment(
        channel=channel,
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        controller_pid=os.getpid(),
        controller_start_token=_controller_token(os.getpid()),
    )
    inventory_path = host_global_root / "legacy-owner-inventory.json"
    inventory_path.write_text(json.dumps(inventory_payload), encoding="utf-8")
    os.chmod(inventory_path, 0o600)
    return _finish_instance_state_deployment(
        channel=channel,
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        inventory_path=inventory_path,
        backup_root=backup_root,
        restore_root=None,
        quiescence_proof=_prove_empty_quiescence(
            channel=channel, host_global_root=host_global_root
        ),
    )


def test_staged_backup_verification_succeeds_on_fresh_deployment(tmp_path) -> None:
    """#4371 AC1: staged-backup verification must not require the drained
    inventory's owner roots to be visible in the verifying process.

    Mirrors the `CI Smoke` `smoke-docker` shape on `main`: an earlier
    deployment completed legacy bootstrap against an empty owner inventory,
    `docker compose down -v` recreated the channel's instance-state volume
    while the host-global ownership root persisted, and a fresh deployment now
    runs with a newly config-bound vault root that (a) holds no ledger lease
    yet and (b) is outside the verifying container's mount namespace.
    """

    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_path = tmp_path / "missing-legacy.md"

    first = _run_fenced_deployment(
        channel="dev",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        inventory_payload=_legacy_owner_inventory_payload([]),
        backup_root=host_global_root / "backups" / "dev" / "latest",
    )
    assert first["restart_fence_cleared"] is True

    # The channel volume is recreated fresh; host-global ownership persists.
    shutil.rmtree(instance_state_root)
    instance_state_root.mkdir()

    # Produce the inventory while the owner root is materialized (the host
    # view), then remove it so the deployment-finish verification runs in a
    # view that cannot see the owner root (the container view).
    vault_root = tmp_path / "ci-vault"
    vault_root.mkdir()
    inventory_payload = _legacy_owner_inventory_payload(
        [{"channel_id": "dev", "root": str(vault_root)}]
    )
    shutil.rmtree(vault_root)

    second = _run_fenced_deployment(
        channel="dev",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        inventory_payload=inventory_payload,
        backup_root=host_global_root / "backups" / "dev" / "latest",
    )
    assert second["restart_fence_cleared"] is True
    backup_manifest = Path(str(second["backup_manifest"]))
    assert backup_manifest.is_file()
    assert not _deployment_fence_path(host_global_root, "dev").exists()

    # The unadopted config candidate must not have minted ownership: backup
    # verification tolerates it without weakening the ledger.
    layout = InstanceStateLayout.for_channel(instance_state_root, "dev")
    ledger_snapshot = InstanceRegistryRuntime.for_paths(
        layout,
        host_global_root,
        initialize_layout=False,
    ).ledger.load()
    assert ledger_snapshot.legacy_bootstrap_complete is True
    assert ledger_snapshot.leases == {}


def test_staged_backup_preserves_adopted_active_lease_across_mount_namespace(
    tmp_path, monkeypatch
) -> None:
    """#4622 AC1: a mounted spelling resolves the adopted active owner."""

    host_global_root = tmp_path / "host-global"
    runtime_root = tmp_path / "runtime-vault"
    inventory_root = tmp_path / "host-vault"
    prod_root = tmp_path / "prod-vault"
    for root in (host_global_root, runtime_root, inventory_root, prod_root):
        root.mkdir()

    original_identity = ownership_ledger_module.resolve_filesystem_root_identity
    aliases = {runtime_root.resolve(), inventory_root.resolve()}

    def mounted_identity(value: str | Path) -> FilesystemRootIdentity:
        identity = original_identity(value)
        if Path(identity.canonical_path) in aliases:
            return FilesystemRootIdentity(identity.canonical_path, 4622, 1)
        return identity

    monkeypatch.setattr(
        ownership_ledger_module, "resolve_filesystem_root_identity", mounted_identity
    )
    monkeypatch.setattr(
        instance_state_module, "resolve_filesystem_root_identity", mounted_identity
    )

    dev = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev"),
        host_global_root,
    )
    prod = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    dev_registration = dev.bootstrap_env_binding(
        vault_root=runtime_root,
        watcher_vault_path=runtime_root,
    )
    prod_registration = prod.bootstrap_env_binding(
        vault_root=prod_root,
        watcher_vault_path=prod_root,
    )

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=prod.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {"channel_id": "dev", "root": str(inventory_root)},
            {
                "channel_id": "prod",
                "vault_binding_id": prod_registration.vault_binding_id,
                "root": str(prod_root),
            },
        ],
    )

    receipt = InstanceStateBackup(prod.layout, prod.ledger).create(
        tmp_path / "backup",
        quiescence_proof=proof,
        owner_receipt_path=owner_receipt,
    )

    assert receipt.manifest_path.is_file()
    assert dev_registration.vault_binding_id in prod.ledger.load().leases


def test_legacy_owner_inventory_resolves_foreign_binding_ids_before_collision_check(
    tmp_path,
) -> None:
    """#5250 AC1: the bound host receipt resolves foreign blank IDs first."""

    host_global_root = tmp_path / "host-global"
    prod = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    dev = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev"),
        host_global_root,
    )
    test = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "test-state", "test"),
        host_global_root,
    )
    prod_root = tmp_path / "prod-vault"
    dev_root = tmp_path / "dev-vault"
    test_root = tmp_path / "test-vault"
    for root in (prod_root, dev_root, test_root):
        root.mkdir()
    prod_registration = prod.bootstrap_env_binding(
        vault_root=prod_root, watcher_vault_path=prod_root
    )
    dev_registration = dev.bootstrap_env_binding(
        vault_root=dev_root, watcher_vault_path=dev_root
    )
    test_registration = test.bootstrap_env_binding(
        vault_root=test_root, watcher_vault_path=test_root
    )
    prod.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=prod.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {"channel_id": "dev", "root": str(dev_root)},
            {"channel_id": "test", "root": str(test_root)},
            {
                "channel_id": "prod",
                "vault_binding_id": prod_registration.vault_binding_id,
                "root": str(prod_root),
            },
        ],
    )

    result = _finish_instance_state_deployment(
        channel="prod",
        instance_state_root=prod.layout.root.parent,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        inventory_path=owner_receipt,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    assert result["restart_fence_cleared"] is True
    assert {
        dev_registration.vault_binding_id,
        test_registration.vault_binding_id,
        prod_registration.vault_binding_id,
    } == set(prod.ledger.load().leases)


def test_deployment_finish_rejects_foreign_blank_binding_without_active_lease(
    tmp_path,
) -> None:
    """#5250 AC1: every foreign receipt owner must resolve or fail closed."""

    host_global_root = tmp_path / "host-global"
    prod = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    dev = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev"),
        host_global_root,
    )
    prod_root = tmp_path / "prod-vault"
    dev_root = tmp_path / "dev-vault"
    prod_root.mkdir()
    dev_root.mkdir()
    prod_registration = prod.bootstrap_env_binding(
        vault_root=prod_root, watcher_vault_path=prod_root
    )
    dev_registration = dev.bootstrap_env_binding(
        vault_root=dev_root, watcher_vault_path=dev_root
    )
    prod.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_payload = json.loads(prod.ledger.path.read_text(encoding="utf-8"))
    del ledger_payload["leases"][dev_registration.vault_binding_id]
    prod.ledger.path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(prod.ledger.path, 0o600)

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=prod.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {"channel_id": "dev", "root": str(dev_root)},
            {
                "channel_id": "prod",
                "vault_binding_id": prod_registration.vault_binding_id,
                "root": str(prod_root),
            },
        ],
    )

    with pytest.raises(
        InstanceStatePreflightError,
        match="host-validated legacy-owner binding or lease recovery is invalid",
    ):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=prod.layout.root.parent,
            host_global_root=host_global_root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=owner_receipt,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )


def test_deployment_finish_recovers_pending_legacy_owner_lease_before_consistency(
    tmp_path,
) -> None:
    """#5250 AC2: a committed registration recovers its pending lease first."""

    host_global_root = tmp_path / "host-global"
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    vault_root = tmp_path / "prod-vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root
    )
    runtime.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_payload = json.loads(runtime.ledger.path.read_text(encoding="utf-8"))
    ledger_payload["leases"][registration.vault_binding_id]["state"] = "pending"
    runtime.ledger.path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(runtime.ledger.path, 0o600)

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(vault_root),
            }
        ],
    )
    vault_root.rename(tmp_path / "prod-vault-unmounted")

    result = _finish_instance_state_deployment(
        channel="prod",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        inventory_path=owner_receipt,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    assert result["restart_fence_cleared"] is True
    assert runtime.ledger.load().leases[registration.vault_binding_id].state == "active"


def test_deployment_finish_recovers_pending_owner_before_missing_registration(
    tmp_path,
) -> None:
    """A pending receipt owner reaches consistency with its new registration."""

    host_global_root = tmp_path / "host-global"
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    vault_root = tmp_path / "prod-vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root
    )
    runtime.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_payload = json.loads(runtime.ledger.path.read_text(encoding="utf-8"))
    ledger_payload["leases"][registration.vault_binding_id]["state"] = "pending"
    runtime.ledger.path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(runtime.ledger.path, 0o600)
    for path in (
        runtime.layout.registry_path,
        runtime.registry.snapshot_path,
        runtime.registry.snapshot_checksum_path,
        runtime.registry.rollback_export_path,
    ):
        path.unlink(missing_ok=True)

    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(vault_root),
            }
        ],
    )

    result = _finish_instance_state_deployment(
        channel="prod",
        instance_state_root=runtime.layout.root.parent,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        inventory_path=owner_receipt,
        backup_root=tmp_path / "backup",
        restore_root=None,
        quiescence_proof=proof,
    )

    assert result["restart_fence_cleared"] is True
    assert set(runtime.registry.load().registrations) == {
        registration.vault_binding_id
    }
    assert runtime.ledger.load().leases[registration.vault_binding_id].state == "active"


def test_deployment_finish_redacts_pending_recovery_filesystem_identity_errors(
    tmp_path, monkeypatch
) -> None:
    """Mount-blind pending recovery must expose only the governed diagnostic."""

    host_global_root = tmp_path / "host-global"
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    vault_root = tmp_path / "prod-vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root
    )
    runtime.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_payload = json.loads(runtime.ledger.path.read_text(encoding="utf-8"))
    ledger_payload["leases"][registration.vault_binding_id]["state"] = "pending"
    runtime.ledger.path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(runtime.ledger.path, 0o600)
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(vault_root),
            }
        ],
    )
    raw_path = str(vault_root)

    def raise_raw_path_error(*args, **kwargs):
        del args, kwargs
        raise FilesystemIdentityError(
            f"cannot resolve filesystem identity for {raw_path}"
        )

    monkeypatch.setattr(
        ownership_ledger_module.OwnershipLedger,
        "recover_or_require_active_from_host_receipt",
        raise_raw_path_error,
    )
    with pytest.raises(
        InstanceStatePreflightError,
        match="host-validated legacy-owner binding or lease recovery is invalid",
    ) as excinfo:
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=runtime.layout.root.parent,
            host_global_root=host_global_root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=owner_receipt,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )
    assert raw_path not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_deployment_finish_keeps_pending_lease_when_consistency_rejects_missing_lease(
    tmp_path,
) -> None:
    """A failed consistency check must not commit pending lease activation."""

    host_global_root = tmp_path / "host-global"
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    vault_root = tmp_path / "prod-vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root, watcher_vault_path=vault_root
    )
    runtime.ledger.bootstrap_legacy_owners(
        [],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    ledger_payload = json.loads(runtime.ledger.path.read_text(encoding="utf-8"))
    ledger_payload["leases"][registration.vault_binding_id]["state"] = "pending"
    runtime.ledger.path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(runtime.ledger.path, 0o600)

    missing_root = tmp_path / "missing-registered-vault"
    missing_root.mkdir()
    runtime.registry.register(
        VaultRegistration(
            "missing-lease-binding",
            f"path:{missing_root}",
            str(missing_root),
        ),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=runtime.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(vault_root),
            },
            {
                "channel_id": "prod",
                "vault_binding_id": "missing-lease-binding",
                "root": str(missing_root),
            },
        ],
    )
    missing_root.rename(tmp_path / "missing-registered-vault-unmounted")

    with pytest.raises(
        InstanceStatePreflightError,
        match="backup registry/ledger consistency verification failed",
    ):
        _finish_instance_state_deployment(
            channel="prod",
            instance_state_root=runtime.layout.root.parent,
            host_global_root=host_global_root,
            legacy_path=tmp_path / "missing-legacy.md",
            inventory_path=owner_receipt,
            backup_root=tmp_path / "backup",
            restore_root=None,
            quiescence_proof=proof,
        )

    assert runtime.ledger.load().leases[registration.vault_binding_id].state == "pending"
    assert "missing-lease-binding" not in runtime.ledger.load().leases


def test_staged_backup_binds_materialized_owner_after_root_leaves_scratch_view(
    tmp_path,
) -> None:
    """A proof-bound owner path may be absent from verifier scratch state."""

    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=vault_root,
        watcher_vault_path=vault_root,
    )
    payloads = runtime.ledger.capture_backup_artifacts(
        capture_registry_artifacts=runtime.registry.capture_backup_artifacts,
    )
    owner_payload = _legacy_owner_inventory_payload(
        [{"channel_id": "prod", "root": str(vault_root)}]
    )
    shutil.rmtree(vault_root)

    staged_ledger, owners = InstanceStateBackup(
        layout, runtime.ledger
    )._verify_staged_backup(
        payloads=payloads,
        owner_payload=owner_payload,
        require_materialized_owner_roots=False,
    )

    assert staged_ledger.leases[registration.vault_binding_id].state == "active"
    assert owners[0].vault_binding_id == registration.vault_binding_id


def test_staged_backup_rejects_ambiguous_adopted_lease_identity(
    tmp_path, monkeypatch
) -> None:
    """#4622 AC2: active lease identity remains unique and fail-closed."""

    host_global_root = tmp_path / "host-global"
    runtime_root = tmp_path / "runtime-vault"
    inventory_root = tmp_path / "host-vault"
    prod_root = tmp_path / "prod-vault"
    for root in (host_global_root, runtime_root, inventory_root, prod_root):
        root.mkdir()

    original_identity = ownership_ledger_module.resolve_filesystem_root_identity
    aliases = {runtime_root.resolve(), inventory_root.resolve()}

    def mounted_identity(value: str | Path) -> FilesystemRootIdentity:
        identity = original_identity(value)
        if Path(identity.canonical_path) in aliases:
            return FilesystemRootIdentity(identity.canonical_path, 4622, 2)
        return identity

    monkeypatch.setattr(
        ownership_ledger_module, "resolve_filesystem_root_identity", mounted_identity
    )
    monkeypatch.setattr(
        instance_state_module, "resolve_filesystem_root_identity", mounted_identity
    )

    dev = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "dev-state", "dev"),
        host_global_root,
    )
    prod = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod"),
        host_global_root,
    )
    dev_registration = dev.bootstrap_env_binding(
        vault_root=runtime_root,
        watcher_vault_path=runtime_root,
    )
    prod_registration = prod.bootstrap_env_binding(
        vault_root=prod_root,
        watcher_vault_path=prod_root,
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=prod.layout,
        host_global_root=host_global_root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {"channel_id": "dev", "root": str(inventory_root)},
            {
                "channel_id": "prod",
                "vault_binding_id": prod_registration.vault_binding_id,
                "root": str(prod_root),
            }
        ],
    )

    ledger_path = prod.ledger.path
    ledger_payload = json.loads(ledger_path.read_text(encoding="utf-8"))
    duplicate_binding_id = "duplicate-active-owner"
    ledger_payload["leases"][duplicate_binding_id] = {
        **ledger_payload["leases"][dev_registration.vault_binding_id],
        "vault_binding_id": duplicate_binding_id,
    }
    ledger_path.write_text(json.dumps(ledger_payload), encoding="utf-8")
    os.chmod(ledger_path, 0o600)

    with pytest.raises(
        InstanceStatePreflightError, match="not unambiguous"
    ):
        InstanceStateBackup(prod.layout, prod.ledger).create(
            tmp_path / "backup",
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )


@pytest.mark.parametrize(
    ("owner_entry", "expected_field"),
    [
        ({"channel_id": "", "root": "/somewhere/vault"}, "channel_id"),
        ({"channel_id": "dev", "root": ""}, "root"),
    ],
)
def test_staged_backup_failure_surfaces_underlying_cause(
    tmp_path, owner_entry, expected_field
) -> None:
    """#4371 AC2: a rejected owner inventory must surface a message naming the
    invalid inventory and the failing owner field, readable from the top-level
    error without reconstructing the chained traceback."""

    instance_state_root = tmp_path / "instance-state"
    host_global_root = tmp_path / "host-global"
    instance_state_root.mkdir()
    host_global_root.mkdir()
    legacy_path = tmp_path / "missing-legacy.md"

    first = _run_fenced_deployment(
        channel="dev",
        instance_state_root=instance_state_root,
        host_global_root=host_global_root,
        legacy_path=legacy_path,
        inventory_payload=_legacy_owner_inventory_payload([]),
        backup_root=host_global_root / "backups" / "dev" / "latest",
    )
    assert first["restart_fence_cleared"] is True
    shutil.rmtree(instance_state_root)
    instance_state_root.mkdir()

    with pytest.raises(InstanceStatePreflightError) as excinfo:
        _run_fenced_deployment(
            channel="dev",
            instance_state_root=instance_state_root,
            host_global_root=host_global_root,
            legacy_path=legacy_path,
            inventory_payload=_legacy_owner_inventory_payload([owner_entry]),
            backup_root=host_global_root / "backups" / "dev" / "latest",
        )
    message = str(excinfo.value)
    assert message == "legacy-owner inventory entries are invalid"
    # The failure must keep the restart fence installed.
    assert _deployment_fence_path(host_global_root, "dev").is_file()


def test_inconsistent_registry_ledger_still_fails_closed(tmp_path) -> None:
    """#4371 AC3: narrowing the live-owner false positive must not weaken the
    real backup/ownership consistency check on the production create() path."""

    layout = InstanceStateLayout.for_channel(tmp_path / "prod-state", "prod")
    runtime = InstanceRegistryRuntime.for_paths(layout, tmp_path / "host-global")
    root = tmp_path / "vault"
    root.mkdir()
    registration = runtime.bootstrap_env_binding(
        vault_root=root,
        watcher_vault_path=root,
    )

    # (a) The authenticated drained inventory claims a live owner binding the
    # ledger does not hold: fail closed, and name the cause at top level.
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(root),
            },
            {
                "channel_id": "prod",
                "vault_binding_id": "forged-live-owner",
                "root": str(tmp_path / "forged-root"),
            },
        ],
    )
    with pytest.raises(InstanceStatePreflightError) as forged:
        InstanceStateBackup(layout, runtime.ledger).create(
            tmp_path / "backup",
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )
    assert "backup registry/ledger consistency verification failed" in str(forged.value)
    assert "one live lease per global owner" in str(forged.value)
    assert not (tmp_path / "backup" / "manifest.json").exists()

    # (b) A binding-less inventory owner whose root IS materialized in the
    # verifying view but holds no ledger lease: the verifier can adjudicate
    # it, and a missing lease is indistinguishable from a ledger that lost
    # one, so the unadopted-candidate skip must not apply. This is the
    # regression fence for the #4371 narrowing.
    _clear_test_deployment_authority(
        layout=layout, host_global_root=runtime.ledger.root
    )
    materialized_unadopted = tmp_path / "materialized-unadopted"
    materialized_unadopted.mkdir()
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(root),
            },
            {
                "channel_id": "prod",
                "root": str(materialized_unadopted),
            },
        ],
    )
    with pytest.raises(InstanceStatePreflightError) as unadopted:
        InstanceStateBackup(layout, runtime.ledger).create(
            tmp_path / "backup",
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )
    assert "backup registry/ledger consistency verification failed" in str(unadopted.value)
    assert "matches no live lease" in str(unadopted.value)
    assert not (tmp_path / "backup" / "manifest.json").exists()

    # (c) A registry registration without any ledger lease: fail closed.
    _clear_test_deployment_authority(
        layout=layout, host_global_root=runtime.ledger.root
    )
    runtime.registry.register(
        VaultRegistration(
            "binding-unleased",
            f"path:{tmp_path / 'other-vault'}",
            str(tmp_path / "other-vault"),
        ),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    proof, owner_receipt = _canonical_test_quiescence_authority(
        layout=layout,
        host_global_root=runtime.ledger.root,
        legacy_path=tmp_path / "missing-legacy.md",
        owners=[
            {
                "channel_id": "prod",
                "vault_binding_id": registration.vault_binding_id,
                "root": str(root),
            }
        ],
    )
    with pytest.raises(InstanceStatePreflightError) as unleased:
        InstanceStateBackup(layout, runtime.ledger).create(
            tmp_path / "backup",
            quiescence_proof=proof,
            owner_receipt_path=owner_receipt,
        )
    assert "backup registry/ledger consistency verification failed" in str(unleased.value)
    assert "one live lease per registration" in str(unleased.value)
    assert not (tmp_path / "backup" / "manifest.json").exists()
