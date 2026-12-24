"""Archive authority substitution and refusal through the real Heimdal entrypoints.

All paths, encrypted bytes, and host command results are synthetic.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.heimdal import local_archive, raw_read_gate, raw_store
from app.ops import heimdal_cold_volume as platform
from tests.api.test_operations_archival_authority import archived_host as api_archive_fixture
from tests.heimdal.test_local_archive import _KEY, _age_memory_record, _insert
from tests.heimdal.test_local_archive_retention import _write_retention_window
from tests.heimdal.test_local_archive_volume import FakeRunner, _materialize_ready_fs, _metadata

pytestmark = pytest.mark.not_pg


@pytest.fixture
def archived_host(tmp_path, monkeypatch):
    yield from api_archive_fixture.__wrapped__(tmp_path, monkeypatch)


@dataclass(frozen=True)
class ReplacementProof:
    archive_ref: str
    mountpoint: Path
    archive_generation: str = "b" * 64
    ready: bool = True


class ReplacementAuthority:
    """A second platform implementation with its own proof identity registry."""

    def __init__(self, metadata):
        self.metadata = metadata
        self.proofs = []

    def load_channel_archive_metadata(self, *, config_root, channel):
        if channel != self.metadata.channel:
            raise platform.ArchiveVolumeRefusedError()
        return self.metadata

    def require_archive_volume_ready(self, metadata, *, expected_channel):
        if metadata is not self.metadata or expected_channel != metadata.channel:
            raise platform.ArchiveVolumeRefusedError()
        proof = ReplacementProof(metadata.archive_id, metadata.mountpoint)
        self.proofs.append(proof)
        return proof

    def is_verified_archive_volume_ready(self, proof, expected_archive_ref, expected_mountpoint):
        return (
            any(proof is issued for issued in self.proofs)
            and proof.ready is True
            and (expected_archive_ref is None or proof.archive_ref == expected_archive_ref)
            and proof.mountpoint == expected_mountpoint
            and proof.archive_generation == "b" * 64
        )


@pytest.fixture
def archive_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.delenv("HEIMDAL_ARCHIVE_METADATA_FILE", raising=False)
    monkeypatch.setenv("HEIMDAL_RAW_STORE_KEY", _KEY.hex())
    monkeypatch.setenv("HEIMDAL_RAW_READ_ALLOWLIST", local_archive.OPERATION_RESTORE_SERVICE)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    raw_store.reset_memory_raw_store()
    metadata = replace(_metadata(tmp_path), channel="test")
    _materialize_ready_fs(metadata)
    config = tmp_path / "config"
    config.mkdir()
    metadata_path = tmp_path / "metadata.json"
    platform.write_archive_metadata(metadata_path, metadata)
    (config / ".env.test.local").write_text(
        f"HEIMDAL_ARCHIVE_METADATA_FILE={metadata_path}\n", encoding="utf-8"
    )
    runner = FakeRunner(metadata)
    monkeypatch.setattr(platform, "_runner", lambda *args, **kwargs: runner)
    vault = tmp_path / "vault"
    _write_retention_window(vault, days=30)
    yield SimpleNamespace(metadata=metadata, config=config, vault=vault, runner=runner,
                          metadata_path=metadata_path)
    raw_store.reset_memory_raw_store()
    raw_store.revoke_cold_archive_binding()


def test_archive_verification_contract(archive_fixture, tmp_path):
    """The same two owner entrypoints accept real and replacement platform authority."""
    fixture = archive_fixture
    for name, authority in (
        ("platform", platform),
        ("replacement", ReplacementAuthority(fixture.metadata)),
    ):
        now = datetime.now(timezone.utc)
        record = _age_memory_record(_insert(f"{name}-single".encode()), now=now)
        target = raw_read_gate.resolve_operation_target(
            raw_read_gate.raw_ref_for(record),
            service_reader=local_archive.OPERATION_RESTORE_SERVICE,
        )
        result = local_archive.run_single_record_archive_operation(
            target, config_root=fixture.config, channel="test", vault_root=fixture.vault,
            request_id=f"{name}-request", archive_volume=authority,
        )
        assert result.receipt.schema == "heimdal_archive_receipt.v1"
        assert result.receipt.archive_generation
        assert result.receipt.content_identity == record.content_identity
        assert result.receipt.archive_token == raw_store._archive_binding_token(fixture.metadata.archive_id)
        second = _age_memory_record(_insert(f"{name}-batch".encode()), now=now)
        receipt = local_archive.run_archive_pass(
            vault_root=fixture.vault, config_root=fixture.config, channel="test",
            archive_volume=authority, now=now,
        )
        assert receipt.healthy and receipt.archived_count == 1
        active = [r for r in raw_store.all_raw_representations(second.id) if r.active]
        assert len(active) == 1 and active[0].storage_kind == "encrypted_local_cold"
    assert fixture.runner.calls  # real platform verification reached the host-command boundary

    # Inspect all imports, including function-local imports. Inject a reverse edge
    # into the same checker to prove the boundary check can fail.
    import ast

    def forbidden(source):
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app.ops"):
                return True
            if isinstance(node, ast.Import) and any(n.name.startswith("app.ops") for n in node.names):
                return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
                return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                return True
        return False

    root = Path(__file__).resolve().parents[2]
    for path in ("app/heimdal/local_archive.py", "app/heimdal/raw_store.py"):
        source = (root / path).read_text(encoding="utf-8")
        assert not forbidden(source)
        assert forbidden(source + "\ndef injected():\n    from app.ops.heimdal_cold_volume import ArchiveVolumeReady\n")


def test_archive_verification_failure_boundary(archive_fixture, tmp_path, monkeypatch):
    """Definite refusal precedes relocation, writes and recovery."""
    fixture = archive_fixture
    now = datetime.now(timezone.utc)
    record = _age_memory_record(_insert(b"refusal"), now=now)
    effects = []

    def unexpected(*args, **kwargs):
        effects.append("effect")
        raise AssertionError("no relocation or recovery on definite refusal")

    monkeypatch.setattr(local_archive, "_ensure_archive_dirs", unexpected)
    monkeypatch.setattr(local_archive, "_durable_write", unexpected)
    monkeypatch.setattr(raw_store, "register_cold_raw_representation", unexpected)
    monkeypatch.setattr(raw_store, "activate_raw_representation", unexpected)
    monkeypatch.setattr(raw_store, "archive_eligible_hot_raw_records", unexpected)

    # Real metadata loading rejects absence and malformed data before selection.
    original = fixture.metadata_path.read_bytes()
    fixture.metadata_path.unlink()
    for malformed in (None, b"{broken", b'{"channel":"test"}'):
        if malformed is not None:
            fixture.metadata_path.write_bytes(malformed)
        receipt = local_archive.run_archive_pass(
            vault_root=fixture.vault, config_root=fixture.config, channel="test",
            archive_volume=platform, now=now,
        )
        assert not receipt.healthy and receipt.reason == "archive_mount_unavailable"
    fixture.metadata_path.write_bytes(original)

    with pytest.raises(platform.ArchiveVolumeRefusedError):
        platform.require_archive_volume_ready(fixture.metadata, expected_channel="dev", runner=fixture.runner)
    with pytest.raises(platform.ArchiveVolumeRefusedError):
        platform.require_archive_volume_ready(
            fixture.metadata, expected_channel="test",
            runner=FakeRunner(fixture.metadata, disk_overrides={"VolumeUUID": "wrong"}),
        )

    proof = platform.require_archive_volume_ready(
        fixture.metadata, expected_channel="test", runner=fixture.runner
    )
    root = fixture.metadata.mountpoint
    counterfeit = SimpleNamespace(ready=True, archive_ref=fixture.metadata.archive_id,
                                   mountpoint=root, archive_generation=proof.archive_generation)
    stale = platform.require_archive_volume_ready(
        fixture.metadata, expected_channel="test", runner=fixture.runner
    )
    object.__setattr__(stale, "archive_generation", "0" * 64)
    for requested_root, requested_ref in (
        (tmp_path / "other", fixture.metadata.archive_id), (root, "other-archive"),
    ):
        with pytest.raises(local_archive.ArchiveDegradedError, match="archive_mount_unavailable"):
            local_archive.relocate_raw_record(
                record, archive_root=requested_root, archive_ref=requested_ref, now=now,
                retention_window_days=30, key=_KEY, volume_ready=lambda: proof,
                volume_verifier=platform.is_verified_archive_volume_ready,
            )
    old_generation = platform.require_archive_volume_ready(
        fixture.metadata, expected_channel="test", runner=fixture.runner
    )
    new_generation = platform._issue_archive_volume_ready(
        fixture.metadata.archive_id, root, _issuer=platform._ARCHIVE_VOLUME_READY_ISSUER,
        archive_generation="f" * 64,
    )
    assert platform.is_verified_archive_volume_ready(new_generation, fixture.metadata.archive_id, root)
    assert not platform.is_verified_archive_volume_ready(old_generation, fixture.metadata.archive_id, root)
    for candidate, requested_root, requested_ref in (
        (old_generation, root, fixture.metadata.archive_id),
        (counterfeit, root, fixture.metadata.archive_id),
        (stale, root, fixture.metadata.archive_id),
        (proof, tmp_path / "other", fixture.metadata.archive_id),
        (proof, root, "other-archive"),
    ):
        with pytest.raises(local_archive.ArchiveDegradedError, match="archive_mount_unavailable"):
            local_archive.relocate_raw_record(
                record, archive_root=requested_root, archive_ref=requested_ref, now=now,
                retention_window_days=30, key=_KEY, volume_ready=lambda: candidate,
                volume_verifier=platform.is_verified_archive_volume_ready,
            )
    assert effects == []
    active = [r for r in raw_store.all_raw_representations(record.id) if r.active]
    assert len(active) == 1 and active[0].storage_kind == "postgres_hot"
    assert not (root / "representations").exists()
    assert not (root / "manifests").exists()


@pytest.mark.parametrize("failure", ["counterfeit", "late_refusal", "after_activation"])
def test_archive_operation_refusal_and_recovery(archived_host, monkeypatch, failure):
    """The real HTTP owner distinguishes definite refusal from a possible effect."""
    from tests.api.test_operations_archival_authority import _command

    host = archived_host
    effects = []
    original_ready = platform.require_archive_volume_ready
    calls = []

    def readiness(*args, **kwargs):
        calls.append(True)
        if failure == "counterfeit":
            return SimpleNamespace(
                ready=True, archive_ref=host.raw_record.id,
                mountpoint=host.archive_root, archive_generation="a" * 64,
            )
        if failure == "late_refusal" and len(calls) == 3:
            raise platform.ArchiveVolumeRefusedError()
        return original_ready(*args, **kwargs)

    monkeypatch.setattr(platform, "require_archive_volume_ready", readiness)
    if failure == "after_activation":
        def stage(stage_name):
            if stage_name == "after_activation":
                effects.append(stage_name)
                raise local_archive._ArchiveVolumePreEffectRefusal("archive_mount_unavailable")
        monkeypatch.setattr(local_archive, "_relocation_stage_hook", stage)
    else:
        def unexpected(*args, **kwargs):
            effects.append("unexpected")
            raise AssertionError("no relocation or recovery on definite refusal")
        monkeypatch.setattr(local_archive, "_ensure_archive_dirs", unexpected)
        monkeypatch.setattr(local_archive, "_durable_write", unexpected)
        monkeypatch.setattr(raw_store, "register_cold_raw_representation", unexpected)
        monkeypatch.setattr(raw_store, "activate_raw_representation", unexpected)

    response = host.client.post("/api/operations", headers=host.headers, json=_command(host))
    assert response.status_code == 200
    payload = response.json()
    active = [r.storage_kind for r in raw_store.all_raw_representations(host.raw_record.id) if r.active]
    if failure == "after_activation":
        assert effects == ["after_activation"]
        assert active == ["encrypted_local_cold"]
        assert payload["status"] == "recovery_required"
        assert payload["receipt"]["payload"]["recovery"] == "read_receipt_before_retry"
        assert list((host.archive_root / "manifests").glob("*.json"))
    else:
        if failure == "late_refusal":
            assert len(calls) == 3
        assert effects == [] and active == ["postgres_hot"]
        assert payload["status"] == "rejected"
        assert payload["receipt"]["payload"]["recovery"] is None
        assert payload["receipt"]["payload"]["effect_id"] is None
        assert not (host.archive_root / "representations").exists()
        assert not (host.archive_root / "manifests").exists()
