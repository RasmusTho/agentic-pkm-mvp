"""Disposable Product journey for the module-boundary transport.

Set YGG_SYNTHETIC_CHANNEL, YGG_SYNTHETIC_RUN_ID and YGG_SYNTHETIC_RESULT
together to run the journey in a separate process. The result is a new private
JSON file. With none set, CI uses a temporary TEST instance and result.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.routes import active_context_selection, capture
from app.instance.local_operator_principal import AuthPosture
from app.instance.runtime import open_default_vault_service
from app.ops.operations_acceptance import digest
from tests._mvr03_principal_harness import run_principal_cutover
from tests._mvr_default_vault_harness import activate, new_runtime
from tests.api._vault_test_helpers import bind_initialized_vault


def _inputs(tmp_path):
    names = ("YGG_SYNTHETIC_CHANNEL", "YGG_SYNTHETIC_RUN_ID", "YGG_SYNTHETIC_RESULT")
    values = [os.environ.get(name) for name in names]
    if all(value is None for value in values):
        return "test", str(uuid4()), tmp_path / "result.json"
    if not all(values):
        raise ValueError("synthetic_inputs_incomplete")
    channel, run, output = values
    if channel not in {"test", "dev"} or str(UUID(run)) != run or not Path(output).is_absolute():
        raise ValueError("synthetic_inputs_invalid")
    return channel, run, Path(output)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _instance(root, patch, channel):
    root.mkdir()
    runtime = new_runtime(root, channel=channel)
    vault = root / "synthetic-vault"
    vault.mkdir()
    manager = bind_initialized_vault(patch, vault, store_dir=root, channel=channel)
    registration = runtime.bootstrap_env_binding(vault_root=vault, watcher_vault_path=vault)
    activate(runtime, registration, root)
    run_principal_cutover(runtime, channel_id=channel, posture=AuthPosture(
        configured_credentials=0, credential=None, loopback_listener_proven=True,
        companion_proxy_configured=False))
    runtime.complete_initialization(registration.vault_binding_id,
        vault_id=manager.context.active_vault_id, local_instance_id=registration.local_instance_id)
    open_default_vault_service(runtime.registry.path).set(registration.vault_binding_id)
    patch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(runtime.registry.path))
    patch.setenv("INSTANCE_OWNERSHIP_ROOT", str(runtime.ledger.root))
    patch.setenv("INDEX_OUTBOX_PATH", str(root / "outbox.jsonl"))
    patch.setenv("STORE_SCHEMA_AUTOCREATE", "false")
    patch.delenv("PKM_CONFIG_ROOT", raising=False)
    patch.setattr(capture, "_offer_question_registration_proposal", lambda **_: None)
    active_context_selection.reset_selection_store_for_tests()
    notes = vault / "Notes"
    notes.mkdir()
    artifacts = {}
    for role in ("read", "edit"):
        identity = str(uuid4())
        path = notes / (role + ".md")
        path.write_text(f"---\nuuid: {identity}\nartifact_class: human_knowledge\ntrust: human\n---\n{role} original.\n")
        artifacts[role] = (identity, path)
    client = TestClient(app)
    response = client.post("/api/companion/active-context/selection",
                           json={"vault_binding_ids": [registration.vault_binding_id]})
    assert response.status_code == 201
    selection = response.json()
    context = selection["context"]
    assert context["vault_binding_ids"] == [registration.vault_binding_id]
    headers = {"X-Active-Context-Session": selection["context_selection_id"]}
    base = {"active_context_ref": context["context_id"], "vault_generation": str(context["generation"]),
            "target_binding_id": registration.vault_binding_id}
    return client, headers, base, context, artifacts


def _read(client, headers, base, artifact, request_id):
    response = client.post("/api/operations", headers=headers, json={**base,
        "operation_id": "artifact.read", "request_id": request_id,
        "targets": [{"artifact_id": artifact}], "arguments": {}})
    assert response.status_code == 200
    return response.json()


def _checked_read(client, headers, base, context, artifact, path, request_id):
    result = _read(client, headers, base, artifact, request_id)
    assert result["status"] == "succeeded" and len(result["items"]) == 1
    item = result["items"][0]
    payload = item["payload"]
    assert item["resource_id"] == artifact
    assert payload["current_locator"] == "Notes/" + path.name
    assert payload["body"].encode() == path.read_bytes()
    assert payload["vault_context"]["vault_binding_id"] == base["target_binding_id"]
    assert payload["vault_context"]["context_id"] == context["context_id"]
    assert payload["freshness"]["state"] == "source_read"
    assert payload["freshness"]["context_generation"] == context["generation"]
    return item["resulting_version"]


def _receipt(client, headers, reference, expected):
    response = client.get("/api/operations/receipts/" + reference, headers=headers)
    if response.status_code != 200 or response.json() != expected:
        raise ValueError("original_receipt_unavailable_or_changed")
    return digest(response.json())


def _update(client, headers, base, artifact, request_id, version, body):
    response = client.post("/api/operations", headers=headers, json={**base,
        "operation_id": "artifact.update", "request_id": request_id,
        "targets": [{"artifact_id": artifact}], "expected_version": version,
        "arguments": {"body": body}})
    assert response.status_code == 200
    return response.json()


def test_synthetic_product_journey(tmp_path, monkeypatch):
    started = time.monotonic()
    channel, run, output = _inputs(tmp_path)
    client, headers, base, context, artifacts = _instance(tmp_path / "instance", monkeypatch, channel)
    read_id, read_path = artifacts["read"]
    edit_id, edit_path = artifacts["edit"]
    before_read, before_edit = read_path.read_bytes(), edit_path.read_bytes()
    _checked_read(client, headers, base, context, read_id, read_path, run + "-read-before")
    version = _checked_read(client, headers, base, context, edit_id, edit_path, run + "-edit-before")
    precondition = client.post("/api/operations/preconditions", headers=headers, json={**base,
        "operation_id": "artifact.update", "request_id": run + "-precondition",
        "targets": [{"artifact_id": edit_id}], "arguments": {"body": "Changed synthetic body.\n"}})
    assert precondition.status_code == 200
    assert precondition.json()["status"] == "observed"
    assert precondition.json()["expected_version"] == version
    reference = run + "-update"
    result = _update(client, headers, base, edit_id, reference, version, "Changed synthetic body.\n")
    assert result["status"] == "convergence_pending"
    assert result["receipt"]["status"] == "committed"
    assert result["convergence"]["source_effect"] == "committed"
    assert result["request_id"] == reference and result["operation_id"] == "artifact.update"
    assert result["context"]["active_context_ref"] == context["context_id"]
    assert result["context"]["vault_generation"] == str(context["generation"])
    assert read_path.read_bytes() == before_read
    after_edit = edit_path.read_bytes()
    assert after_edit != before_edit
    assert after_edit.split(b"---\n", 2)[:2] == before_edit.split(b"---\n", 2)[:2]
    assert after_edit.endswith(b"Changed synthetic body.\n")
    _checked_read(client, headers, base, context, read_id, read_path, run + "-read-after")
    final_version = _checked_read(client, headers, base, context, edit_id, edit_path, run + "-edit-after")
    assert final_version != version
    assert result["items"][0]["resource_id"] == edit_id
    assert result["items"][0]["resulting_version"] == final_version
    receipt_hash = _receipt(client, headers, reference, result)
    evidence = {"channel": channel, "run_id": run, "elapsed_seconds": time.monotonic() - started,
        "source_sha256": {"read": _hash(before_read), "edit_before": _hash(before_edit),
                          "edit_after": _hash(after_edit)},
        "receipt_ref": reference, "receipt_sha256": receipt_hash, "receipt_retrieved": True}
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(evidence, stream, sort_keys=True)


def test_synthetic_product_refusal(tmp_path, monkeypatch):
    channel, run = "test", str(uuid4())
    client, headers, base, context, artifacts = _instance(tmp_path / "instance", monkeypatch, channel)
    edit_id, edit_path = artifacts["edit"]
    before = edit_path.read_bytes()
    version = _checked_read(client, headers, base, context, edit_id, edit_path, run + "-read")
    wrong = {**base, "active_context_ref": str(uuid4())}
    assert _read(client, headers, wrong, edit_id, run + "-wrong")["status"] != "succeeded"
    stale = _update(client, headers, base, edit_id, run + "-stale", "invalid-version", "No change.\n")
    assert stale["status"] not in {"succeeded", "convergence_pending"}
    assert edit_path.read_bytes() == before
    result = _update(client, headers, base, edit_id, run + "-valid", version, "Valid change.\n")
    assert result["receipt"]["status"] == "committed"
    _receipt(client, headers, run + "-valid", result)
    changed = edit_path.read_bytes()
    stale = _update(client, headers, base, edit_id, run + "-old-version", version, "No change.\n")
    assert stale["status"] not in {"succeeded", "convergence_pending"}
    assert edit_path.read_bytes() == changed
    with pytest.raises(ValueError, match="original_receipt"):
        _receipt(client, headers, run + "-missing", result)
    with pytest.raises(ValueError, match="original_receipt"):
        _receipt(client, headers, run + "-valid", {**result, "operation_id": "altered"})
    with monkeypatch.context() as patch:
        patch.setenv("YGG_SYNTHETIC_CHANNEL", "prod")
        patch.setenv("YGG_SYNTHETIC_RUN_ID", run)
        patch.setenv("YGG_SYNTHETIC_RESULT", str(tmp_path / "never"))
        with pytest.raises(ValueError, match="synthetic_inputs_invalid"):
            _inputs(tmp_path)
        assert not (tmp_path / "never").exists()
