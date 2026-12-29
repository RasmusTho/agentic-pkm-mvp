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


def scoped_fixture(binding_id, operation_id, sources=None, channel="test"):
    synthetic_qualification = sources is None
    sources = source_templates(operation_id) if sources is None else sources
    current = {**identity(channel), "operation_id": operation_id}
    inventory = {role: {k: row[k] for k in ("artifact_id", "path", "seed_sha256")}
                 for role, row in sources.items()}
    projected = {
        role: {"artifact_id": sources[role]["artifact_id"], "path": sources[role]["path"],
               "source_sha256": hashlib.sha256(sources[role]["text"].encode()).hexdigest(),
               "source_store_match": True, "store_index_match": True, "store_locator_match": True,
               "index_locator_match": True, "link_read_checked": True}
        for role in ("read", "edit")
    }
    if synthetic_qualification:
        projected["edit"]["source_sha256"] = "9" * 64
    selection = {"principal_id": "synthetic-operator", "instance_identity": "synthetic-instance",
                 "vault_binding_ids": [binding_id], "context_id": "synthetic-context", "generation": 1}
    slot = "edit" if channel == "test" else "dev-smoke"
    target = inventory["edit"]["artifact_id"]
    receipt_id = "acceptance:" + operation_id + ":" + slot
    receipt = {"request_id": receipt_id, "operation_id": "artifact.update",
               "receipt": {"status": "committed"}, "convergence": {"source_effect": "committed"},
               "context": {"active_context_ref": "synthetic-context", "vault_generation": "1"},
               "items": [{"resource_id": target, "resulting_version": projected["edit"]["source_sha256"]}]}
    binding = {"identity": current, "binding_id": binding_id, "principal_id": selection["principal_id"],
               "instance_identity": selection["instance_identity"], "selection": selection,
               "slots": [{"id": slot, "intent": {"operation_id": "artifact.update",
                         "targets": [{"artifact_id": target}]}}], "source_inventory": inventory}
    from app.ops.operations_acceptance import digest
    return {"binding": binding, "sources": projected, "receipts": {receipt_id: receipt},
            "native_doctor": {"checked": True, "status": "healthy"},
            "native_invariants": {"checked": True, "status": "healthy", "receipt_hashes": {receipt_id: digest(receipt)}},
            "source_store_index_links": {"checked": True, "status": "healthy", "sources": projected}}


def _check_native_retained_path(tmp_path, monkeypatch):
    """Run the actual native reader and caller against synthetic journal/IO ports."""
    import json
    from dataclasses import replace
    from types import SimpleNamespace
    from app.ops import native_operations_acceptance_runner as native_module
    from app.ops.postgres_deploy import DeployPlan, DeployReceipt
    from app.ops.postgres_deploy_linux import LinuxConfig
    from app.ops.pg_acceptance import MINIMUM_SELECTED, PgAcceptanceError, identity as pg_identity

    base = identity()
    producer_name = "tests/operations/module_boundary_acceptance.py"
    producer = tmp_path / producer_name
    producer.parent.mkdir(parents=True)
    producer.write_bytes(Path(acceptance.__file__).read_bytes())
    base["producer_hashes"] = {producer_name: hashlib.sha256(producer.read_bytes()).hexdigest()}
    operations = {channel: str(uuid4()) for channel in ("test", "dev")}
    plans, configs, probes, source_text = {}, {}, {}, {}

    def record(channel, operation, plan):
        pg = {**pg_identity(plan.revision, plan.image_digest, channel, operation),
              "result": "passed", "selected": MINIMUM_SELECTED, "passed": MINIMUM_SELECTED,
              "resource_tree": base["resource_tree"], "app_image_id": base["api_image_id"],
              "report_hash": "8" * 64}
        return DeployReceipt(operation, channel, "deploy", "committed", "committed", pg_acceptance=pg)

    class Journal:
        def __init__(self, channel):
            self.channel = channel
            self.current = operations[channel]
            self.receipts = {}
            self.requests = {}
            self.historical_reads = []

        def read(self):
            return self.receipts.get(self.current)

        def current_request(self):
            return self.requests.get(self.current)

        def operation_receipt(self, operation):
            self.historical_reads.append(operation)
            return self.receipts.get(operation)

        def operation_request(self, operation):
            return self.requests.get(operation)

    for channel, operation in operations.items():
        plan = DeployPlan(channel, base["source_sha"], ("api", "companion-ui"), (),
                          image_digest=base["image_digest"])
        journal = Journal(channel)
        journal.receipts[operation] = record(channel, operation, plan)
        journal.requests[operation] = ({"operation_id": operation, "bootstrap": False}, plan)
        configs[channel] = SimpleNamespace(root=tmp_path, journal=journal)
        plans[channel] = plan

    api_ids = {"test": "d" * 64, "dev": "7" * 64}
    restarted_id = "9" * 64
    process_changed = [False]

    def running(self, root, revision, image_digest, receipt):
        channel = receipt["channel"]
        current = configs[channel].journal.current
        api_id = api_ids[channel] if current == operations[channel] else restarted_id
        if channel == "test" and process_changed[0]:
            api_id = "6" * 64
        return {"api": {"Id": api_id, "Image": base["api_image_id"], "Config": {"Labels": {}}},
                "companion-ui": {"Id": "e" * 64, "Image": base["ui_image_id"]}}

    def docker(argv, **kwargs):
        assert argv[:2] == ["docker", "exec"] and argv[-1] == "probe"
        channel = "test" if argv[2] in {api_ids["test"], restarted_id, "6" * 64} else "dev"
        return json.dumps(probes[channel])

    with monkeypatch.context() as patch:
        patch.setattr(LinuxConfig, "load", lambda channel, **_: configs[channel])
        patch.setattr(native_module.NativeChannel, "_qualified_running", running)
        patch.setattr(native_module.NativeChannel, "_package", lambda *_: base["sidecar"])
        patch.setattr(native_module.NativeChannel, "_resources",
                      lambda *_: (base["resource_hashes"], base["producer_hashes"]))
        patch.setattr(native_module.NativeChannel, "_git", lambda *_: base["resource_tree"])
        patch.setattr(native_module, "command", docker)
        identities = {}
        for channel, operation in operations.items():
            native = native_module.NativeChannel(channel, operation)
            identities[channel] = native.candidate_identity()[1]
            sources = source_templates(operation)
            sources["edit"]["text"] += "Synthetic changed content.\n"
            source_text[channel] = sources
            probe = scoped_fixture("binding-" + channel, operation, sources, channel=channel)
            probe["binding"]["identity"] = identities[channel]
            probes[channel] = probe

        # The separately authorized fixed successor is now current. The
        # original request and receipt remain available through native history.
        successor = identities["test"]["restart_operation_id"]
        journal = configs["test"].journal
        journal.receipts[successor] = record("test", successor, plans["test"])
        journal.requests[successor] = ({"operation_id": successor, "bootstrap": False}, plans["test"])
        journal.current = successor
        starts, calls = [], []
        swap_process = [False]

        class Response:
            def __init__(self, status, body):
                self.status_code, self.body = status, body
            def json(self):
                return self.body

        class Client:
            def __init__(self, *, base_url, **kwargs):
                self.channel = "test" if base_url.endswith("18002") else "dev"
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def post(self, path, *, json, **kwargs):
                calls.append((self.channel, path))
                binding = probes[self.channel]["binding"]
                if path == "/api/companion/active-context/selection":
                    return Response(201, {"context": binding["selection"], "context_selection_id": "opaque"})
                assert path == "/api/operations" and json["operation_id"] == "artifact.read"
                if self.channel == "test" and swap_process[0]:
                    process_changed[0] = True
                target = json["targets"][0]["artifact_id"]
                role = next(role for role in ("read", "edit") if source_text[self.channel][role]["artifact_id"] == target)
                source = source_text[self.channel][role]
                context = binding["selection"]
                return Response(200, {"status": "succeeded", "items": [{"resource_id": target, "payload": {
                    "current_locator": source["path"], "body": source["text"],
                    "vault_context": {"vault_binding_id": binding["binding_id"], "context_id": context["context_id"],
                                      "context_generation": context["generation"]},
                    "freshness": {"state": "source_read", "context_generation": context["generation"]}}}]})
            def get(self, path, **kwargs):
                calls.append((self.channel, "receipt"))
                receipt = next(iter(probes[self.channel]["receipts"].values()))
                return Response(200, receipt)

        def isolated(_, ident):
            starts.append(ident["source_sha"])
            return {"status": "ISOLATED_PASS", "source_sha": ident["source_sha"],
                "resource_tree": ident["resource_tree"], "image_id": ident["api_image_id"],
                "isolation": "network-none-readonly-tmpfs", "junit_sha256": "8" * 64,
                "started_at": 1, "finished_at": 2,
                "cases": {name: {"status": "passed", "seconds": 0.1} for name in acceptance.ISOLATED_CASES}}

        patch.setattr(acceptance, "run_isolated", isolated)
        patch.setattr(acceptance.httpx, "Client", Client)
        result = acceptance.run(operations["test"], operations["dev"], tmp_path)
        assert result["status"] == "PASS"
        assert result["native_restart_bindings"]["test"]["operation_id"] == successor
        assert operations["test"] in journal.historical_reads
        assert len(starts) == 1 and len(calls) == 8

        # Retained qualification cannot silently adopt a later process under
        # the same successor receipt.
        native = native_module.NativeChannel("test", operations["test"])
        acceptance.qualified_identity(native)
        process_changed[0] = True
        with pytest.raises(OperationsAcceptanceRefusal, match="native_process_changed_during_read"):
            acceptance.qualified_identity(native)
        process_changed[0] = False

        # An unqualified process replacement during observation cannot pass.
        starts.clear()
        calls.clear()
        swap_process[0] = True
        blocked = acceptance.run(operations["test"], operations["dev"], tmp_path)
        assert blocked["status"] == "BLOCKED" and blocked["live"]["test"]["status"] == "blocked"
        assert blocked["source_replays"] == 0
        swap_process[0] = process_changed[0] = False

        # All failures below must precede isolated execution and Product contact.
        starts.clear()
        calls.clear()
        original_probe = probes["test"]
        from copy import deepcopy
        for change in ("foreign_actor", "foreign_source", "uncertain", "missing_provision"):
            bad = deepcopy(original_probe)
            reference = next(iter(bad["receipts"]))
            if change == "foreign_actor":
                bad["binding"]["selection"]["principal_id"] = "foreign"
            elif change == "foreign_source":
                bad["sources"]["edit"]["artifact_id"] = "foreign"
            elif change == "uncertain":
                bad["receipts"][reference]["convergence"]["source_effect"] = "unknown"
            else:
                bad["binding"]["slots"] = []
            probes["test"] = bad
            with pytest.raises(OperationsAcceptanceRefusal):
                acceptance.run(operations["test"], operations["dev"], tmp_path)
            assert not starts and not calls
        probes["test"] = original_probe

        journal.current = str(uuid4())
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.run(operations["test"], operations["dev"], tmp_path)
        assert not starts and not calls
        journal.current = successor
        successor_receipt = journal.receipts[successor]
        journal.receipts[successor] = replace(successor_receipt, terminal_result="failed")
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.run(operations["test"], operations["dev"], tmp_path)
        assert not starts and not calls
        journal.receipts[successor] = successor_receipt

        # A foreign candidate may have a valid individual native receipt.
        dev_journal = configs["dev"].journal
        dev_operation = operations["dev"]
        foreign_plan = replace(plans["dev"], image_digest="sha256:" + "6" * 64)
        dev_journal.receipts[dev_operation] = record("dev", dev_operation, foreign_plan)
        dev_journal.requests[dev_operation] = ({"operation_id": dev_operation, "bootstrap": False}, foreign_plan)
        with pytest.raises(OperationsAcceptanceRefusal, match="same_candidate_dev_required"):
            acceptance.run(operations["test"], dev_operation, tmp_path)
        assert not starts and not calls

        # A corrupt original PG receipt is rejected by the real historical reader.
        dev_journal.receipts[dev_operation] = record("dev", dev_operation, plans["dev"])
        dev_journal.requests[dev_operation] = ({"operation_id": dev_operation, "bootstrap": False}, plans["dev"])
        original = journal.receipts[operations["test"]]
        journal.receipts[operations["test"]] = replace(original, pg_acceptance={**original.pg_acceptance, "result": "failed"})
        with pytest.raises(PgAcceptanceError):
            acceptance.run(operations["test"], dev_operation, tmp_path)
        assert not starts and not calls

def test_candidate_and_effect_qualification(monkeypatch, tmp_path):
    _check_native_retained_path(tmp_path, monkeypatch)
    current = scoped_fixture("binding-a", str(uuid4()))
    ident = current["binding"]["identity"]
    dev = {**ident, "channel": "dev", "operation_id": str(uuid4())}
    acceptance.require_channel_pair(ident, dev)
    acceptance.require_same_candidate(ident, ident, "test")
    assert acceptance.qualify_observation(current, ident)["binding"]["binding_id"] == "binding-a"
    from copy import deepcopy
    for field in ("source_sha", "image_digest", "resource_tree", "api_container_id"):
        changed = {**ident, field: "9" * (64 if field == "api_container_id" else 40)}
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.require_same_candidate(changed, ident, "test")
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.require_channel_pair(ident, {**dev, "execution_kind": "premerge"})
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.require_channel_pair(ident, {**dev, "source_sha": "9" * 40})
    for change in ("unhealthy", "missing_authority", "wrong_scope", "uncertain", "stale", "foreign_receipt", "wrong_version"):
        bad = deepcopy(current)
        reference = next(iter(bad["receipts"]))
        if change == "unhealthy":
            bad["native_doctor"]["status"] = "unhealthy"
        elif change == "missing_authority":
            bad["binding"]["slots"] = []
        elif change == "wrong_scope":
            bad["binding"]["selection"]["vault_binding_ids"] = ["other"]
        elif change == "uncertain":
            bad["receipts"][reference]["convergence"]["source_effect"] = "unknown"
        elif change == "stale":
            bad["sources"]["edit"]["source_sha256"] = bad["binding"]["source_inventory"]["edit"]["seed_sha256"]
        elif change == "wrong_version":
            bad["receipts"][reference]["items"][0]["resulting_version"] = "0" * 64
            bad["native_invariants"]["receipt_hashes"][reference] = acceptance.digest(bad["receipts"][reference])
        else:
            bad["native_invariants"]["receipt_hashes"][reference] = "0" * 64
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.qualify_observation(bad, ident)

    # A refused probe never opens the Product client or issues a source effect.
    class Native:
        def __init__(self, channel, operation):
            self.channel = channel

        def candidate_identity(self):
            return tmp_path, ident if self.channel == "test" else dev

        def observe(self):
            return {**current, "native_doctor": {"checked": True, "status": "unhealthy"}}

    monkeypatch.setattr(acceptance, "NativeChannel", Native)
    monkeypatch.setattr(acceptance, "qualified_identity", lambda native: native.candidate_identity())
    monkeypatch.setattr(acceptance, "existing_pg_evidence", lambda *_: {"synthetic": True})
    monkeypatch.setattr(acceptance, "run_isolated", lambda *_: {"status": "ISOLATED_PASS"})
    monkeypatch.setattr(acceptance.httpx, "Client", lambda **_: pytest.fail("contact before qualification"))
    with pytest.raises(OperationsAcceptanceRefusal, match="current_native_synthetic_binding_unqualified"):
        acceptance.run("test-op", "dev-op", tmp_path)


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
        from copy import deepcopy
        broken = deepcopy(fixtures[0])
        broken["sources"]["edit"]["source_sha256"] = "0" * 64
        with pytest.raises(OperationsAcceptanceRefusal, match="scoped_source_or_freshness_mismatch"):
            acceptance.scoped_sources(client, broken)
        foreign = deepcopy(fixtures[0])
        foreign["sources"] = fixtures[1]["sources"]
        with pytest.raises(OperationsAcceptanceRefusal, match="scoped_read_unavailable"):
            acceptance.scoped_sources(client, foreign)


def _isolated_rebind_failure(tmp_path, monkeypatch):
    from tests._mvr06b_handoff_harness import background_ids, mvr06b_instance, pick, stub_settings_reload, supervisor

    runtime, first, (second,) = mvr06b_instance(tmp_path, monkeypatch)
    reloads = stub_settings_reload(monkeypatch)
    faults = []
    owner = supervisor(runtime)
    old = owner.start()
    original = runtime.open_settings_rebind_store().read()
    assert old.binding_id == first.vault_binding_id

    def fail_before_commit(stage):
        if stage == "acknowledge":
            faults.append(stage)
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
    assert owner.reconcile().binding_id == first.vault_binding_id
    assert background_ids(runtime) == (first.vault_binding_id,)
    assert faults == ["acknowledge"]
    assert all(path != Path(second.path) for path in reloads)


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
    from tests.architecture.test_builder_tool_binding import _plan

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("AUDIT_LOG_PATH", raising=False)
    monkeypatch.delenv("MCP_VAULT_ENABLE", raising=False)
    db = tmp_path / "builder.sqlite3"
    class ForbiddenBinding(BuilderOpsMCPBinding):
        def execute_tool(self, **kwargs):
            pytest.fail("disabled Builder tool reached its effect owner")

    plan = _plan(db)
    plan.context["tool_settings"]["mcp_builderops_enable"] = False
    result = Orchestrator(executor=MockPlanExecutor(mcp_tool_binding=ForbiddenBinding())).run_plan(plan)[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert not db.exists()


def _isolated_receipts(tmp_path, monkeypatch):
    from app.api.native_operations_acceptance import native_probe
    from tests.operations import _operations_acceptance_harness as harness

    monkeypatch.setenv("EMBED_PROFILE", "deterministic")
    monkeypatch.setattr(harness, "identity", lambda channel: {
        **identity(channel), "execution_kind": "premerge", "operation_id": harness.OPERATION})
    instance = harness.host(tmp_path, monkeypatch, channel="dev")
    slot = instance.binding["slots"][0]
    selection = instance.binding["selection"]
    command = {**slot["intent"], "request_id": "acceptance:" + harness.OPERATION + ":dev-smoke",
               "active_context_ref": selection["context_id"], "vault_generation": str(selection["generation"]),
               "target_binding_id": instance.binding_id}
    response = instance.client.post("/api/operations", json=command, headers=instance.headers)
    assert response.status_code == 200
    assert response.json()["receipt"]["status"] == "committed"
    assert response.json()["context"]["active_context_ref"] == selection["context_id"]
    assert response.json()["context"]["vault_generation"] == str(selection["generation"])
    assert response.json()["items"][0]["resulting_version"] is not None
    harness.seed_derived(instance)
    observed = native_probe(instance.runtime.registry.path)
    receipt = observed["receipts"][command["request_id"]]
    # Exercise the native payload shape under a synthetic deployed identity.
    from copy import deepcopy
    qualified = deepcopy(observed)
    qualified["binding"]["identity"]["execution_kind"] = "deployed"
    acceptance.qualify_observation(qualified, qualified["binding"]["identity"])
    proof = {"binding": observed["binding"], "sources": {r: observed["sources"][r] for r in ("read", "edit")},
             "original_receipt": receipt}
    result = acceptance.scoped_read(instance.client, proof)
    assert result["original_receipt_sha256"] == acceptance.digest(receipt)
    with pytest.raises(OperationsAcceptanceRefusal, match="retained_receipt_unavailable"):
        acceptance.scoped_read(instance.client, {**proof, "original_receipt": {**receipt, "status": "changed"}})


@pytest.mark.parametrize("scenario", acceptance.SCENARIOS)
def test_scoped_runtime_journeys(tmp_path, monkeypatch, scenario):
    journeys = {
        "scoped_visibility_and_freshness": _isolated_scoped_reads,
        "rebind_or_drain_failure": _isolated_rebind_failure,
        "retained_metadata_and_receipts": _isolated_receipts,
        "host_refusal_before_archive": _isolated_archive_refusal,
        "disabled_builder_tooling": _isolated_builder_disabled,
    }
    root = tmp_path / scenario
    root.mkdir()
    journeys[scenario](root, monkeypatch)


def _check_isolated_dispatch(tmp_path, monkeypatch, ident, isolated):
    """Exercise the real dispatcher with only the Docker and process ports replaced."""
    import json
    from subprocess import CompletedProcess

    calls = []
    state = {}

    def docker(argv):
        calls.append(argv[1])
        if argv[1:3] == ["image", "inspect"]:
            return json.dumps({"id": ident["api_image_id"], "revision": ident["source_sha"],
                "digests": ["example@" + ident["image_digest"]], "volumes": None})
        if argv[1] == "create":
            assert "--pull=never" in argv and "--read-only" in argv
            assert argv[argv.index("--network") + 1] == "none"
            assert argv[argv.index("--cap-drop") + 1] == "ALL"
            state["name"] = argv[argv.index("--name") + 1]
            mount = argv[argv.index("--mount") + 1]
            state["source"] = mount.split("src=", 1)[1].split(",dst=", 1)[0]
            return "a" * 64
        if argv[1] == "inspect":
            return json.dumps({"id": "a" * 64, "name": "/" + state["name"], "owner": state["name"],
                "image": ident["api_image_id"], "network": "none", "readonly": True, "capdrop": ["ALL"],
                "privileged": False, "ports": None, "security": ["no-new-privileges"],
                "tmpfs": {"/tmp": "rw"}, "state": "exited", "exit": 0,
                "mounts": [{"Type": "bind", "Source": state["source"], "Destination": "/candidate", "RW": False}]})
        if argv[1] == "rm":
            assert argv[-1] == "a" * 64
            return ""
        pytest.fail("unexpected Docker action")

    def start(argv, **kwargs):
        assert argv[-5:] == ["docker", "start", "--attach", "--interactive", "a" * 64]
        assert json.loads(kwargs["input"])["resource_hashes"] == ident["resource_hashes"]
        proof = {key: isolated[key] for key in ("cases", "junit_sha256")}
        return CompletedProcess(argv, 0, "YGG_MODULE_BOUNDARY=" + json.dumps(proof), "")

    with monkeypatch.context() as patch:
        patch.setattr(acceptance, "require_local_candidate", lambda *_: ident["resource_tree"])
        patch.setattr(acceptance, "materialize_candidate", lambda *_: ident["resource_tree"])
        patch.setattr(acceptance, "command", docker)
        patch.setattr(acceptance.subprocess, "run", start)
        result = acceptance.run_isolated(tmp_path, ident)
        acceptance.require_isolated_evidence(result, ident)
        assert calls.count("create") == 1 and calls.count("rm") == 1
        calls.clear()
        patch.setattr(acceptance.subprocess, "run", lambda argv, **_: CompletedProcess(argv, 1, "", ""))
        with pytest.raises(OperationsAcceptanceRefusal, match="isolated_execution_failed"):
            acceptance.run_isolated(tmp_path, ident)
        assert calls.count("create") == 1 and calls.count("rm") == 1


def test_same_candidate_receipt_completeness(tmp_path, monkeypatch):
    import json
    from xml.etree import ElementTree as ET

    report = tmp_path / "report.xml"
    root = ET.Element("testsuite")
    for name in acceptance.ISOLATED_CASES:
        ET.SubElement(root, "testcase", name=name, time="0.1")
    report.write_bytes(ET.tostring(root))
    result = acceptance.parse_isolated_report(report)
    assert set(result["cases"]) == set(acceptance.ISOLATED_CASES)
    for tag in ("skipped", "failure", "error"):
        node = ET.SubElement(root[0], tag)
        report.write_bytes(ET.tostring(root))
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.parse_isolated_report(report)
        root[0].remove(node)
    root.remove(root[0])
    report.write_bytes(ET.tostring(root))
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.parse_isolated_report(report)

    current = scoped_fixture("binding-a", str(uuid4()))
    ident = current["binding"]["identity"]
    dev = scoped_fixture("binding-b", str(uuid4()), channel="dev")
    identities = {"test": ident, "dev": dev["binding"]["identity"]}
    class Native:
        restart_binding = None
        def __init__(self, channel, operation):
            self.channel = channel

        def candidate_identity(self):
            return tmp_path, identities[self.channel]

        def observe(self):
            return current if self.channel == "test" else dev

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    monkeypatch.setattr(acceptance, "NativeChannel", Native)
    monkeypatch.setattr(acceptance, "qualified_identity", lambda native: native.candidate_identity())
    monkeypatch.setattr(acceptance, "existing_pg_evidence", lambda *_: {"synthetic": True})
    isolated = {"status": "ISOLATED_PASS", "source_sha": ident["source_sha"],
        "resource_tree": ident["resource_tree"], "image_id": ident["api_image_id"],
        "isolation": "network-none-readonly-tmpfs", "junit_sha256": "8" * 64,
        "started_at": 1, "finished_at": 2,
        "cases": {name: {"status": "passed"} for name in acceptance.ISOLATED_CASES}}
    _check_isolated_dispatch(tmp_path, monkeypatch, ident, isolated)
    monkeypatch.setattr(acceptance, "run_isolated", lambda *_: isolated)
    monkeypatch.setattr(acceptance.httpx, "Client", Client)
    monkeypatch.setattr(acceptance, "scoped_read", lambda _, proof: {"binding_id": proof["binding"]["binding_id"]})
    passed = acceptance.run("test-op", "dev-op", tmp_path)
    assert passed["status"] == "PASS" and len(passed["live"]) == 2
    assert passed["isolated"]["status"] == "ISOLATED_PASS"
    for bad in ({**isolated, "status": "BLOCKED"}, {**isolated, "source_sha": "9" * 40},
                {**isolated, "cases": {}}, {**isolated, "image_id": "sha256:" + "9" * 64}):
        with pytest.raises(OperationsAcceptanceRefusal):
            acceptance.require_isolated_evidence(bad, ident)
    identities["dev"] = {**identities["dev"], "image_digest": "sha256:" + "9" * 64}
    with pytest.raises(OperationsAcceptanceRefusal, match="same_candidate_dev_required"):
        acceptance.run("test-op", "dev-op", tmp_path)
    # No receipt may be reused across a different running process.
    with pytest.raises(OperationsAcceptanceRefusal):
        acceptance.require_same_candidate({**ident, "api_container_id": "9" * 64}, ident, "test")
    assert json.dumps(passed)
    monkeypatch.setattr(acceptance, "PRIVATE_ROOT", tmp_path)
    tmp_path.chmod(0o700)
    destination = tmp_path / "receipt.json"
    acceptance.require_private_destination(destination)
    destination.write_text("synthetic")
    with pytest.raises(OperationsAcceptanceRefusal, match="private_output_required"):
        acceptance.require_private_destination(destination)
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OperationsAcceptanceRefusal, match="private_output_required"):
        acceptance.require_private_destination(link / "new.json")


def test_isolated_readonly_image_invocation(tmp_path, monkeypatch):
    """Exercise the assembled Docker invocation without a host Docker daemon."""
    import json
    from types import SimpleNamespace

    ident = identity()
    calls = []
    image = {"id": ident["api_image_id"], "revision": ident["source_sha"],
             "digests": ["example@" + ident["image_digest"]], "volumes": None}
    monkeypatch.setattr(acceptance, "require_local_candidate", lambda *_: ident["resource_tree"])
    monkeypatch.setattr(acceptance, "materialize_candidate", lambda *_: ident["resource_tree"])
    monkeypatch.setattr(acceptance, "isolated_container_state", lambda *_, **kw: {"state": "exited", "exit": 0})

    def command(argv):
        calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            assert 'index .Config "Volumes"' in argv[4]
            return json.dumps(image)
        if argv[1] == "create":
            return "a" * 64
        assert argv[1:3] == ["rm", "--force"]
        return ""

    def execute(argv, **kwargs):
        calls.append(argv)
        assert "--resource" in argv and "pytest-not-pg" in argv
        assert argv[1] == str(tmp_path / "scripts/run_with_host_lease.py")
        assert kwargs["cwd"] == tmp_path / "native-root"
        proof = {"cases": {name: {"status": "passed", "seconds": 0.1} for name in acceptance.ISOLATED_CASES},
                 "junit_sha256": "8" * 64}
        return SimpleNamespace(returncode=0, stdout="YGG_MODULE_BOUNDARY=" + json.dumps(proof))

    monkeypatch.setattr(acceptance, "command", command)
    monkeypatch.setattr(acceptance.subprocess, "run", execute)
    proof = acceptance.run_isolated(tmp_path, ident, lease_root=tmp_path / "native-root")
    acceptance.require_isolated_evidence(proof, ident)
    create = next(argv for argv in calls if argv[:2] == ["docker", "create"])
    assert "--read-only" in create and create[create.index("--network") + 1] == "none"
    assert "PYTHONPATH=/candidate" in create and "PYTHONSAFEPATH=1" in create
    assert create[-5:] == ["python", "-I", "-B", "-c", acceptance.ISOLATED_PROGRAM]
    assert 'os.chdir("/tmp")' in acceptance.ISOLATED_PROGRAM
    assert "for name in ISOLATED_CASES" in acceptance.ISOLATED_PROGRAM
    compile(acceptance.ISOLATED_PROGRAM, "<isolated>", "exec")
    calls.clear()
    image["volumes"] = {"/data": {}}
    with pytest.raises(OperationsAcceptanceRefusal, match="isolated_image_unqualified"):
        acceptance.run_isolated(tmp_path, ident)
    assert len(calls) == 1


def _split_hosts(tmp_path, monkeypatch):
    """Two independent synthetic hosts; only their SSH and Product ports are fake."""
    import contextlib
    import io
    import shlex
    import subprocess
    from tests.operations import module_boundary_transport as transport
    from tests.operations import module_boundary_split as split

    operations = {channel: str(uuid4()) for channel in ("test", "dev")}
    fixtures, bodies = {}, {}
    for channel, operation in operations.items():
        sources = source_templates(operation)
        fixture = scoped_fixture("binding-" + channel, operation, channel=channel)
        body = {role: sources[role]["text"] + (" changed" if role == "edit" else "") for role in ("read", "edit")}
        fixture["sources"]["edit"]["source_sha256"] = hashlib.sha256(body["edit"].encode()).hexdigest()
        reference = next(iter(fixture["receipts"]))
        fixture["receipts"][reference]["items"][0]["resulting_version"] = fixture["sources"]["edit"]["source_sha256"]
        fixture["native_invariants"]["receipt_hashes"][reference] = acceptance.digest(fixture["receipts"][reference])
        fixtures[channel], bodies[channel] = fixture, body
    state = {"host": None, "calls": [], "reads": [], "isolated": 0, "failure": None}

    class Native:
        restart_binding = None
        def __init__(self, channel, operation):
            assert state["host"] == channel and operations[channel] == operation
            self.channel, self.operation = channel, operation

        def observe(self):
            assert state["host"] == self.channel
            return fixtures[self.channel]

    def qualified(native):
        assert state["host"] == native.channel
        return tmp_path, fixtures[native.channel]["binding"]["identity"]

    def pg(native, ident):
        return {"source_sha": ident["source_sha"], "image_digest": ident["image_digest"],
                "resource_tree": ident["resource_tree"], "app_image_id": ident["api_image_id"],
                "selected": 10, "passed": 10, "report_hash": "8" * 64}

    def response(code, value):
        return SimpleNamespace(status_code=code, json=lambda: value)

    class Client:
        def __init__(self, *, base_url, **kwargs):
            self.channel = "test" if base_url.endswith("18002") else "dev"
            assert state["host"] == self.channel
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def post(self, path, *, json, **kwargs):
            binding = fixtures[self.channel]["binding"]
            if path == "/api/companion/active-context/selection":
                assert json["vault_binding_ids"] == [binding["binding_id"]]
                return response(201, {"context": binding["selection"], "context_selection_id": "private-carrier"})
            assert path == "/api/operations" and json["operation_id"] == "artifact.read"
            state["reads"].append(json["request_id"])
            role = json["request_id"].rsplit(":", 1)[-1]
            source = fixtures[self.channel]["sources"][role]
            selection = binding["selection"]
            return response(200, {"status": "succeeded", "items": [{"resource_id": source["artifact_id"],
                "payload": {"current_locator": source["path"], "body": bodies[self.channel][role],
                    "vault_context": {"vault_binding_id": binding["binding_id"], "context_id": selection["context_id"],
                                      "context_generation": selection["generation"]},
                    "freshness": {"state": "source_read", "context_generation": selection["generation"]}}}]})
        def get(self, path, **kwargs):
            from urllib.parse import unquote
            receipt = next(iter(fixtures[self.channel]["receipts"].values()))
            assert unquote(path).endswith(receipt["request_id"])
            return response(200, receipt)

    def ssh(argv, **kwargs):
        assert argv[0] == "/usr/bin/ssh" and "StrictHostKeyChecking=yes" in argv
        assert "ForwardAgent=no" in argv and "ClearAllForwardings=yes" in argv
        channel = {"ygg-test": "test", "ygg-dev": "dev"}[argv[-2]]
        remote = shlex.split(argv[-1])
        assert remote[:6] == ["sudo", "-n", "/opt/yggdrasil/bws-deploy-runtime/bin/python", "-I", "-B", "-c"]
        assert remote[6] == transport.BOOTSTRAP
        args = remote[7:]
        assert args[0] == channel
        state["calls"].append((channel, args[4], args[2]))
        if state["failure"] == (channel, args[4]):
            return subprocess.CompletedProcess(argv, 1, "", "")
        state["host"] = channel
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                fixture = fixtures[channel]
                installed = {"identity": fixture["binding"]["identity"], "restart": None,
                             "binding_sha256": acceptance.digest(fixture["binding"])}
                transport.native_endpoint(*args, installed)
            return subprocess.CompletedProcess(argv, 0, output.getvalue(), "")
        finally:
            state["host"] = None

    ident = fixtures["test"]["binding"]["identity"]
    isolated = {"status": "ISOLATED_PASS", "source_sha": ident["source_sha"],
        "resource_tree": ident["resource_tree"], "image_id": ident["api_image_id"],
        "isolation": "network-none-readonly-tmpfs", "junit_sha256": "8" * 64,
        "started_at": 1, "finished_at": 2,
        "cases": {name: {"status": "passed"} for name in acceptance.ISOLATED_CASES}}
    def isolate(*args, **kwargs):
        assert kwargs["lease_root"] == tmp_path
        state["isolated"] += 1
        assert [x[:2] for x in state["calls"][:2]] == [("test", "qualify"), ("dev", "qualify")]
        return isolated

    monkeypatch.setattr(acceptance, "NativeChannel", Native)
    monkeypatch.setattr(acceptance, "qualified_identity", qualified)
    monkeypatch.setattr(acceptance, "existing_pg_evidence", pg)
    monkeypatch.setattr(acceptance, "require_local_candidate", lambda *_: ident["resource_tree"])
    monkeypatch.setattr(acceptance, "git_read", lambda *_: ident["source_sha"])
    monkeypatch.setattr(acceptance, "run_isolated", isolate)
    monkeypatch.setattr(acceptance.httpx, "Client", Client)
    monkeypatch.setattr(transport.subprocess, "run", ssh)
    monkeypatch.setattr(acceptance, "PRIVATE_ROOT", tmp_path)
    tmp_path.chmod(0o700)
    return operations, fixtures, state, split, transport


def test_split_host_module_boundary_acceptance(tmp_path, monkeypatch, capsys):
    import json
    import sys
    operations, _, state, _, _ = _split_hosts(tmp_path, monkeypatch)
    output = tmp_path / "receipt.json"
    monkeypatch.setattr(sys, "argv", ["module_boundary_acceptance", "--transport", "split",
        "--test-operation", operations["test"], "--dev-operation", operations["dev"], "--output", str(output)])
    assert acceptance.main() == 0
    summary = json.loads(capsys.readouterr().out)
    receipt = json.loads(output.read_text())
    assert summary == {"status": "PASS", "receipt_sha256": acceptance.digest(receipt)}
    assert state["isolated"] == 1
    assert [row[:2] for row in state["calls"]] == [
        ("test", "qualify"), ("dev", "qualify"), ("test", "isolate"),
        ("test", "observe"), ("dev", "observe"), ("test", "qualify"), ("dev", "qualify")]
    assert len({row[2] for row in state["calls"]}) == 1
    assert len(state["reads"]) == 4 and all(receipt["run"] in request for request in state["reads"])
    assert receipt["live"]["test"]["proof"]["binding_id"] == "binding-test"
    assert receipt["live"]["dev"]["proof"]["binding_id"] == "binding-dev"
    assert output.stat().st_mode & 0o777 == 0o600


def test_split_host_module_boundary_refusal(tmp_path, monkeypatch):
    from copy import deepcopy
    operations, fixtures, state, split, transport = _split_hosts(tmp_path, monkeypatch)
    output = tmp_path / "receipt.json"
    run = str(uuid4())
    revision = fixtures["test"]["binding"]["identity"]["source_sha"]
    with pytest.raises(OperationsAcceptanceRefusal):
        transport.native_transport("prod", operations["test"], run, revision, "qualify")
    response = transport.native_transport("test", operations["test"], run, revision, "qualify")
    for key, value in (("run", str(uuid4())), ("channel", "dev"), ("operation", str(uuid4())),
                       ("revision", "9" * 40), ("observation_sha256", "bad")):
        bad = {**response, key: value}
        with pytest.raises(OperationsAcceptanceRefusal):
            split.qualified_response(bad, "test", operations["test"], run, revision, "qualify", "none")
    state["calls"].clear()
    state["failure"] = ("dev", "qualify")
    with pytest.raises(OperationsAcceptanceRefusal):
        split.run_split(operations["test"], operations["dev"], tmp_path, output)
    assert state["isolated"] == 0 and not state["reads"]
    state["failure"] = None
    original = deepcopy(fixtures["dev"])
    fixtures["dev"]["native_invariants"]["status"] = "unhealthy"
    with pytest.raises(OperationsAcceptanceRefusal):
        split.run_split(operations["test"], operations["dev"], tmp_path, output)
    fixtures["dev"] = original
    state["failure"] = ("dev", "observe")
    with pytest.raises(OperationsAcceptanceRefusal):
        split.run_split(operations["test"], operations["dev"], tmp_path, output)
    assert state["isolated"] == 1
    calls = len(state["calls"])
    state["failure"] = None
    with pytest.raises(OperationsAcceptanceRefusal, match="partial_run_requires_native_reconciliation"):
        split.run_split(operations["test"], operations["dev"], tmp_path, output, resume=True)
    assert len(state["calls"]) == calls

    # A completed boundary can start a new run, but its stored proofs cannot
    # be promoted into that run, even if the private checkpoint is modified.
    output = tmp_path / "recovery.json"
    write = split.write_private
    def interrupt(path, value, **kwargs):
        write(path, value, **kwargs)
        if value.get("phase") == "test_observed" and value.get("in_flight") is None:
            raise RuntimeError("synthetic interruption")
    monkeypatch.setattr(split, "write_private", interrupt)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        split.run_split(operations["test"], operations["dev"], tmp_path, output)
    progress = output.with_name(output.name + ".progress")
    saved = split.read_private(progress)
    saved["isolated"] = {"status": "FORGED"}
    saved["live"] = {"test": {"binding_id": "forged"}}
    write(progress, saved)
    monkeypatch.setattr(split, "write_private", write)
    result = split.run_split(operations["test"], operations["dev"], tmp_path, output, resume=True)
    assert result["run"] != saved["run"] and result["predecessor"]["run"] == saved["run"]
    assert result["isolated"]["status"] == "ISOLATED_PASS"
    assert result["live"]["test"]["proof"]["binding_id"] == "binding-test"
    # Drift on TEST after its read but during DEV must not yield PASS.
    output = tmp_path / "drift.json"
    original_endpoint = transport.native_endpoint
    def drift(*args):
        original_endpoint(*args)
        if args[0] == "dev" and args[4] == "observe":
            fixtures["test"]["binding"]["identity"] = {
                **fixtures["test"]["binding"]["identity"], "api_container_id": "9" * 64}
    monkeypatch.setattr(transport, "native_endpoint", drift)
    with pytest.raises(OperationsAcceptanceRefusal):
        split.run_split(operations["test"], operations["dev"], tmp_path, output)
    assert not output.exists()
    monkeypatch.undo()
    _check_native_bootstrap_authority(tmp_path)


def test_split_bootstrap_imports_native_reader(tmp_path):
    """Run the real import chain and Git materialization with synthetic native I/O."""
    import json
    import os
    import py_compile
    import shutil
    import subprocess
    import sys

    from tests.operations.module_boundary_transport import BOOTSTRAP

    repo = Path(__file__).resolve().parents[2]
    root = tmp_path.resolve() / "installed"
    root.mkdir()
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--", "app", "mimer_runtime", "llm_contract"],
        check=True, capture_output=True,
    ).stdout.decode().split("\0")
    for name in filter(None, [*tracked, "scripts/__init__.py", "scripts/yaml_roundtrip.py",
                               "tests/operations/module_boundary_transport.py"]):
        source, target = repo / name, root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    helper = root / "scripts/yaml_roundtrip.py"
    (root / "scripts/unqualified.py").write_text("VALUE = 1\n")
    with helper.open("a") as stream:
        stream.write('\nSOURCE_MARKER = "candidate"\n')
    transport = root / "tests/operations/module_boundary_transport.py"
    with transport.open("a") as stream:
        stream.write("""
def native_endpoint(*args):
    from scripts import yaml_roundtrip
    from app.heimdal import settings_notes
    try:
        import scripts.unqualified
    except ModuleNotFoundError:
        pass
    else:
        raise AssertionError("unqualified script imported")
    assert yaml_roundtrip.SOURCE_MARKER == "candidate"
    assert Path(yaml_roundtrip.__file__).is_relative_to(Path(__file__).resolve().parents[2])
    assert Path(settings_notes.__file__).is_relative_to(Path(__file__).resolve().parents[2])
    Path(os.environ["CANDIDATE_MARKER"]).write_text(yaml_roundtrip.SOURCE_MARKER)
""")
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-qm", "candidate")
    revision = git("rev-parse", "HEAD")
    git("rm", "scripts/yaml_roundtrip.py")
    git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-qm", "missing helper")
    missing_revision = git("rev-parse", "HEAD")
    shutil.copyfile(repo / "scripts/yaml_roundtrip.py", helper)
    with helper.open("a") as stream:
        stream.write('\nSOURCE_MARKER = "candidate"\n')
    py_compile.compile(str(helper), doraise=True)
    timestamp = helper.stat().st_mtime_ns
    helper.write_text(helper.read_text().replace('SOURCE_MARKER = "candidate"', 'SOURCE_MARKER = "installed"'))
    os.utime(helper, ns=(timestamp, timestamp))

    config_dir = tmp_path.resolve() / "config"
    config_dir.mkdir()
    config = config_dir / "test.json"
    operation = str(uuid4())
    config.write_text(json.dumps({"root": str(root)}))
    config.chmod(0o600)
    marker = tmp_path.resolve() / "executed"
    env["CANDIDATE_MARKER"] = str(marker)
    # Keep the real imports, source checks, Git archive and module switch intact.
    # Substitute only host identity, config location and native observation I/O.
    program = ('import socket; socket.gethostname = lambda: "ygg-test"\n' + BOOTSTRAP
        .replace('Path("/etc/yggdrasil/bws-deploy")', f"Path({str(config_dir)!r})")
        .replace("info.st_uid != 0", "info.st_uid != os.getuid()")
        .replace("os.geteuid() != 0", "False")
        .replace("except Exception:\n    print", "except Exception:\n    import traceback; traceback.print_exc()\n    print")
        .replace("native = NativeChannel(channel, operation)", """
    from types import SimpleNamespace
    assert sys.modules["scripts.yaml_roundtrip"].SOURCE_MARKER == "installed"
    assert "app.heimdal.settings_notes" in sys.modules
    LinuxConfig.load = lambda *a, **kw: SimpleNamespace(root=root,
        journal=SimpleNamespace(read=lambda: SimpleNamespace(operation_id=operation)))
    NativeChannel.candidate_identity = lambda self: (root, {"source_sha": revision,
        "operation_id": operation, "execution_kind": "deployed"})
    NativeChannel.observe = lambda self: {"binding": {"synthetic": True}}
    native = NativeChannel(channel, operation)"""))

    def execute(sha=revision, code=program):
        return subprocess.run([sys.executable, "-I", "-B", "-c", code, "test", operation,
            str(uuid4()), sha, "qualify", "none"], env=env, capture_output=True, text=True, timeout=60)

    accepted = execute()
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert marker.read_text() == "candidate"
    marker.unlink()
    assert execute(missing_revision).returncode != 0 and not marker.exists()
    assert execute("9" * 40).returncode != 0 and not marker.exists()
    ambient = ('import sys, types; sys.modules["scripts"] = types.ModuleType("scripts")\n' + program)
    assert execute(code=ambient).returncode != 0 and not marker.exists()
    helper.chmod(0o666)
    assert execute().returncode != 0 and not marker.exists()
    helper.chmod(0o644)
    helper.parent.chmod(0o777)
    assert execute().returncode != 0 and not marker.exists()
    helper.parent.chmod(0o755)
    helper.rename(helper.with_suffix(".original"))
    helper.symlink_to(helper.with_suffix(".original"))
    assert execute().returncode != 0 and not marker.exists()
    helper.unlink()
    assert execute().returncode != 0 and not marker.exists()


def _check_native_bootstrap_authority(tmp_path):
    """Run the actual bootstrap against a synthetic installed owner and Git tree."""
    import json
    import os
    import subprocess
    import sys
    from tests.operations.module_boundary_transport import BOOTSTRAP

    tmp_path = tmp_path.resolve()
    root = tmp_path / "installed"
    root.mkdir()
    files = {
        "app/__init__.py": "",
        "app/ops/__init__.py": "",
        "app/ops/operations_acceptance.py": (
            "import hashlib, json\ndef digest(x): return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()\n"),
        "app/ops/postgres_deploy_linux.py": """
import json, os
from pathlib import Path
from types import SimpleNamespace
class LinuxConfig:
    @classmethod
    def load(cls, *args, **kwargs):
        data = json.loads(Path(os.environ["SYNTHETIC_CONFIG"]).read_text())
        return SimpleNamespace(root=Path(data["root"]),
            journal=SimpleNamespace(read=lambda: SimpleNamespace(operation_id=data["operation"])))
""",
        "app/ops/native_operations_acceptance_runner.py": """
import json, os
from pathlib import Path
class NativeChannel:
    restart_binding = None
    def __init__(self, channel, operation): pass
    def candidate_identity(self):
        data = json.loads(Path(os.environ["SYNTHETIC_CONFIG"]).read_text())
        return Path(data["root"]), {"source_sha": data["revision"], "operation_id": data["operation"],
                                    "execution_kind": "deployed"}
    def observe(self): return {"binding": {"synthetic": True}}
""",
        "tests/operations/module_boundary_transport.py": """
import os
from pathlib import Path
def native_endpoint(*args):
    Path(os.environ["CANDIDATE_MARKER"]).write_text("authorized")
    print("synthetic candidate executed")
""",
    }
    for name, contents in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-qm", "candidate")
    revision = git("rev-parse", "HEAD")
    (root / "note").write_text("new installed HEAD")
    git("add", "note")
    git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-qm", "installed")
    # The installed native owner can have a separately installed version.
    with (root / "app/ops/postgres_deploy_linux.py").open("a") as stream:
        stream.write("\n# installed owner differs from Git\n")
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config = config_dir / "test.json"
    operation = str(uuid4())
    config.write_text(json.dumps({"root": str(root), "operation": operation, "revision": revision}))
    config.chmod(0o600)
    marker = tmp_path / "executed"
    env.update(SYNTHETIC_CONFIG=str(config), CANDIDATE_MARKER=str(marker))
    # Change only the OS identity and config location for the synthetic host.
    program = ('import socket; socket.gethostname = lambda: "ygg-test"\n' + BOOTSTRAP
        .replace('Path("/etc/yggdrasil/bws-deploy")', f"Path({str(config_dir)!r})")
        .replace("info.st_uid != 0", "info.st_uid != os.getuid()")
        .replace("os.geteuid() != 0", "False")
        .replace("except Exception:\n    print", "except Exception:\n    import traceback; traceback.print_exc()\n    print"))
    def execute(sha):
        return subprocess.run([sys.executable, "-I", "-B", "-c", program, "test", operation,
            str(uuid4()), sha, "qualify", "none"], env=env, capture_output=True, text=True, timeout=60)
    rejected = execute("9" * 40)
    assert rejected.returncode != 0 and not marker.exists()
    accepted = execute(revision)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert marker.read_text() == "authorized" and "synthetic candidate executed" in accepted.stdout
