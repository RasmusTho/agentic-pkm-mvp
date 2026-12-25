"""Contract proof for the bounded module acceptance entrypoint.

All mutations and injected failures here belong to isolated temporary Product
fixtures. They are never deployed acceptance or live operator authority.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.ops.operations_acceptance import (
    PROFILE, SELECTION_HASH, OperationsAcceptanceRefusal, source_templates,
)
from tests.operations import module_boundary_acceptance as acceptance


def identity(channel="test"):
    return {
        "profile": PROFILE, "selection_hash": SELECTION_HASH, "channel": channel,
        "source_sha": "a" * 40, "image_digest": "sha256:" + "b" * 64,
        "resource_tree": "c" * 40, "execution_kind": "deployed",
        "activation_scope": "full", "operation_id": str(uuid4()),
        "api_container_id": "d" * 64, "ui_container_id": "e" * 64,
        "api_image_id": "sha256:" + "f" * 64, "ui_image_id": "sha256:" + "1" * 64,
        "native_receipt_sha256": "2" * 64, "resource_hashes": {"app/a.py": "3" * 64},
        "producer_hashes": {"tests/a.py": "4" * 64},
        "sidecar": {"source_sha": "a" * 40, "distribution": "mimer-mcp-sidecar",
            "files": {"a": "5" * 64}, "sdk_files": {"b": "6" * 64},
            "runtime": {"python": "test"}, "browser": {"playwright": "test", "executable_sha256": "7" * 64}},
    }


def scoped_fixture(binding_id, operation_id, sources=None):
    sources = source_templates(operation_id) if sources is None else sources
    inventory = {role: {k: row[k] for k in ("artifact_id", "path", "seed_sha256")}
                 for role, row in sources.items()}
    projected = {
        role: {"artifact_id": sources[role]["artifact_id"], "path": sources[role]["path"],
               "source_sha256": hashlib.sha256(sources[role]["text"].encode()).hexdigest(),
               "source_store_match": True, "store_index_match": True, "store_locator_match": True,
               "index_locator_match": True, "link_read_checked": True}
        for role in ("read", "edit")
    }
    return {"status": "PASS", "binding": {"identity": identity(), "binding_id": binding_id,
            "principal_id": "synthetic-operator", "instance_identity": "synthetic-instance",
            "source_inventory": inventory},
            "observations": [{"id": "source_store_index_links", "proof": {"sources": projected}}]}


def test_candidate_and_effect_qualification(monkeypatch, tmp_path):
    current = identity()
    first = scoped_fixture("binding-a", str(uuid4()))
    second = scoped_fixture("binding-b", str(uuid4()))
    acceptance.require_bindings([first, second], current, "test")
    for bad in (
        [first], [first, first],
        [first, {**second, "status": "BLOCKED"}],
        [first, {**second, "binding": {**second["binding"], "principal_id": "other"}}],
        [first, {**second, "binding": {**second["binding"], "identity": {
            **second["binding"]["identity"], "source_sha": "9" * 40}}}],
        [first, {**second, "binding": {**second["binding"], "identity": {
            **second["binding"]["identity"], "api_container_id": "8" * 64}}}],
        [first, {**second, "binding": {**second["binding"], "identity": {
            **second["binding"]["identity"], "execution_kind": "premerge"}}}],
    ):
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.require_bindings(bad, current, "test")

    # The real entrypoint must refuse a bad original before opening a Product
    # client. Only the native identity and receipt ports are substituted.
    class Native:
        def __init__(self, channel, operation):
            self.channel = channel

        def candidate_identity(self):
            return tmp_path, {**current, "channel": self.channel}

    monkeypatch.setattr(acceptance, "NativeChannel", Native)
    monkeypatch.setattr(acceptance, "require_producer", lambda *_: None)
    monkeypatch.setattr(acceptance, "read_original_test_receipt", lambda _: first)
    monkeypatch.setattr(acceptance.httpx, "Client", lambda **_: pytest.fail("contact before qualification"))
    with pytest.raises(OperationsAcceptanceRefusal, match="independent_same_instance_bindings_required"):
        acceptance.run("test-op", "dev-op", [tmp_path / "a", tmp_path / "b"], tmp_path / "dev")

    # Two historical receipts cannot authorize a second current binding.
    # The native probe is read-only and a mismatch stops before any session.
    class CurrentNative(Native):
        def observe(self):
            return {"binding": first["binding"]}

    monkeypatch.setattr(acceptance, "NativeChannel", CurrentNative)
    monkeypatch.setattr(acceptance, "read_original_test_receipt",
                        lambda path: first if path.name == "a" else second)
    dev = {**first, "binding": {**first["binding"], "identity": {**current, "channel": "dev"}}}
    monkeypatch.setattr(acceptance, "read_dev_receipt", lambda *_: dev)
    with pytest.raises(OperationsAcceptanceRefusal, match="current_native_synthetic_binding_unqualified"):
        acceptance.run("test-op", "dev-op", [tmp_path / "a", tmp_path / "b"], tmp_path / "dev")


def _isolated_scoped_reads(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.api.app import app
    from app.api.routes import active_context_selection as selection
    from tests._mvr03_principal_harness import provisioned_instance
    from tests.helpers.vault_settings import initialize_test_vault

    runtime, first, extra, principal = provisioned_instance(tmp_path, extra_roots=("two",))
    second = extra[0]
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(runtime.layout.registry_path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(runtime.ledger.root))
    monkeypatch.setenv("PKM_ENVIRONMENT", runtime.layout.channel_id)
    monkeypatch.setenv("STORE_BACKEND", "memory")
    selection.reset_selection_store_for_tests()
    fixtures = []
    for registration in (first, second):
        root = Path(registration.path)
        initialize_test_vault(root)
        runtime.complete_initialization(registration.vault_binding_id,
            vault_id="vault-" + registration.vault_binding_id,
            local_instance_id=registration.local_instance_id)
        operation_id = str(uuid4())
        sources = source_templates(operation_id)
        sources["edit"]["text"] += "Synthetic changed content.\n"
        for role in ("read", "edit"):
            target = root / sources[role]["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(sources[role]["text"], encoding="utf-8")
        receipt = scoped_fixture(registration.vault_binding_id, operation_id, sources)
        receipt["binding"]["principal_id"] = principal.local_operator_role_id
        receipt["binding"]["instance_identity"] = runtime.registry.load().app_install_id
        fixtures.append(receipt)
    with TestClient(app) as client:
        results = [acceptance.scoped_sources(client, receipt)[0] for receipt in fixtures]
        assert results[0]["read"]["artifact_id"] != results[1]["read"]["artifact_id"]
        # The real Product read is checked against the original source hash.
        broken = scoped_fixture(first.vault_binding_id, str(uuid4()))
        broken["binding"] = fixtures[0]["binding"]
        broken["observations"] = fixtures[0]["observations"]
        broken["observations"][0]["proof"]["sources"]["edit"]["source_sha256"] = "0" * 64
        with pytest.raises(OperationsAcceptanceRefusal, match="scoped_source_or_freshness_mismatch"):
            acceptance.scoped_sources(client, broken)


def _isolated_rebind_failure(tmp_path, monkeypatch):
    from tests._mvr06b_handoff_harness import mvr06b_instance, pick, stub_settings_reload, supervisor

    runtime, first, (second,) = mvr06b_instance(tmp_path, monkeypatch)
    stub_settings_reload(monkeypatch)
    owner = supervisor(runtime)
    old = owner.start()
    original = runtime.open_settings_rebind_store().read()
    assert old.binding_id == first.vault_binding_id

    def fail_before_commit(stage):
        if stage == "acknowledge":
            raise RuntimeError("synthetic acknowledgement failure")

    monkeypatch.setattr("app.instance.settings_rebind._activation_fault_point", fail_before_commit)
    with pytest.raises(RuntimeError, match="synthetic acknowledgement failure"):
        pick(runtime, second.vault_binding_id)
    after = runtime.open_settings_rebind_store().read()
    assert after.phase != "prepared"
    assert after.candidate_binding_id == original.candidate_binding_id
    with owner.effect() as lifecycle:
        assert lifecycle.binding_id == first.vault_binding_id
    assert owner.reconcile().binding_id == first.vault_binding_id


def _isolated_archive_refusal(tmp_path, monkeypatch):
    from app.ops import heimdal_cold_volume
    from app.operations import OperationStatus
    from app.operations.archival_operations import ARCHIVE_OPERATION_ID, ArchivalOperationServerConfig
    from app.heimdal import local_archive
    from tests.operations.test_archival_operations import _delegation, _kernel, _request

    config_root = tmp_path / "config"
    config_root.mkdir(parents=True)
    monkeypatch.delenv("HEIMDAL_ARCHIVE_METADATA_FILE", raising=False)
    monkeypatch.setattr("app.operations.archival_operations.resolve_operation_restore_target",
        lambda raw_ref, *, service_reader: SimpleNamespace(raw_ref=raw_ref, artifact_id="raw-1",
            generation=7, representation_id="representation-1"))
    monkeypatch.setattr(local_archive.raw_store, "archive_relocation_lease", lambda: nullcontext())
    monkeypatch.setattr(local_archive.raw_read_gate, "revalidate_operation_target", lambda current, **_: current)
    monkeypatch.setattr(local_archive.raw_store, "resolve_active_raw_record", lambda _: SimpleNamespace(id="raw-1"))
    monkeypatch.setattr(local_archive.raw_store, "all_raw_representations",
        lambda _: [SimpleNamespace(active=True, id="representation-1", raw_generation=7)])
    monkeypatch.setattr(local_archive, "relocate_raw_record",
        lambda *a, **k: pytest.fail("archive move before host qualification"))
    config = ArchivalOperationServerConfig(config_root, "test", tmp_path, archive_volume=heimdal_cold_volume)
    result = _kernel(config).execute(_request(ARCHIVE_OPERATION_ID), _delegation(ARCHIVE_OPERATION_ID))
    assert result.status is OperationStatus.REJECTED
    assert result.warnings == ("archive_volume_refused",)
    assert result.receipt.payload["recovery"] is None


def _isolated_builder_disabled(tmp_path, monkeypatch):
    from app.builderops.boundary import BuilderOpsMCPBinding
    from app.orchestrator.executor import MockPlanExecutor
    from app.orchestrator.runtime import Orchestrator
    from tests.architecture.test_builder_tool_binding import _isolate, _plan

    _isolate(monkeypatch)
    db = tmp_path / "builder.sqlite3"
    class ForbiddenBinding(BuilderOpsMCPBinding):
        def execute_tool(self, **kwargs):
            pytest.fail("disabled Builder tool reached its effect owner")

    plan = _plan(db)
    plan.context["tool_settings"]["mcp_builderops_enable"] = False
    result = Orchestrator(executor=MockPlanExecutor(mcp_tool_binding=ForbiddenBinding())).run_plan(plan)[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert not db.exists()


def test_scoped_runtime_journeys(tmp_path, monkeypatch):
    _isolated_scoped_reads(tmp_path / "scoped", monkeypatch)
    _isolated_rebind_failure(tmp_path / "rebind", monkeypatch)
    _isolated_archive_refusal(tmp_path / "archive", monkeypatch)
    _isolated_builder_disabled(tmp_path / "builder", monkeypatch)


def test_same_candidate_receipt_completeness(tmp_path, monkeypatch):
    first = scoped_fixture("binding-a", str(uuid4()))
    current = first["binding"]["identity"]
    acceptance.require_same_candidate(current, current, "test")
    for field in ("source_sha", "image_digest", "resource_tree", "api_container_id"):
        changed = {**current, field: "9" * (64 if field == "api_container_id" else 40)}
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.require_same_candidate(changed, current, "test")
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.require_same_candidate({**current, "execution_kind": "premerge"}, current, "test")
    first["observations"][0]["proof"]["sources"]["read"]["store_index_match"] = False
    with pytest.raises(OperationsAcceptanceRefusal, match="original_scoped_projection_unqualified"):
        acceptance.source_evidence(first, "read")
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.read_dev_receipt(tmp_path / "missing.json", {})
