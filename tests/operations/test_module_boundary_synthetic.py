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
    if channel not in {"test", "dev"} or str(UUID(run)) != run or Path(output).parent != Path("/tmp"):
        raise ValueError("synthetic_inputs_invalid")
    return channel, run, Path(output)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _instance(root, patch, channel):
    root.mkdir()
    patch.setenv("INGEST_INVALID_REPORT_PATH", str(root / "ingest-invalid.jsonl"))
    patch.setenv("LOCKED_FILES_LOG_PATH", str(root / "locked-files.jsonl"))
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
    patch.setenv("STORE_BACKEND", "memory")
    patch.setenv("LLM_PROVIDER", "mock")
    patch.setenv("LLM_FORCE_PROVIDER", "mock")
    patch.setenv("LLM_FORCE_MODEL", "mock")
    patch.setenv("EMBED_PRIMARY_PROVIDER", "mock")
    patch.setenv("EMBED_PROFILE", "deterministic")
    patch.setenv("COMPANION_CREATE_COOLDOWN_SECONDS", "0")
    patch.delenv("PKM_CONFIG_ROOT", raising=False)
    patch.setattr(capture, "_offer_question_registration_proposal", lambda **_: None)
    active_context_selection.reset_selection_store_for_tests()
    from app.vault.layout import load_layout
    notes = vault / load_layout(vault).desk_folder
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
    return client, headers, base, context, artifacts, vault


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
    assert payload["current_locator"] == path.parent.name + "/" + path.name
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


def _projections(vault, artifacts, binding):
    from app.index.artifact_metadata import compute_indexed_content_hash
    from app.index.doctor import diagnose_index, inspect_source_projections
    from app.ingest.vault_alpha import run_vault_alpha_ingest_paths

    summary = run_vault_alpha_ingest_paths(vault, [path for _, path in artifacts.values()], force=True)
    assert summary.errors == 0 and summary.vector_projection_errors == 0 and summary.ingested == len(artifacts)
    observed = inspect_source_projections(tuple(UUID(identity) for identity, _ in artifacts.values()),
                                          vault_binding_id=binding)
    doctor = diagnose_index(use_cache=False)
    assert doctor["status"] in {"ok", "warn"} and not doctor["rebuild_required"]
    evidence = {}
    for role, (identity, path) in artifacts.items():
        row = observed[identity]
        source_text = path.read_text().split("---", 2)[-1].strip()
        def locator(value):
            if not isinstance(value, str):
                return None
            value = value.removeprefix("vault://")
            candidate = Path(value)
            if candidate.is_absolute():
                try:
                    candidate = candidate.relative_to(vault)
                except ValueError:
                    return None
            return candidate.as_posix()
        expected = path.relative_to(vault).as_posix()
        assert source_text and source_text in row["object_text"]
        assert row["store_content_hash"] == row["index_content_hash"] == compute_indexed_content_hash(source_text)
        assert locator(row["store_source_ref"]) == expected
        assert locator(row["index_source_ref"]) == expected
        assert not any(row["neighbors"].values()) and "[[" not in source_text
        evidence[role] = {"store": row["store_content_hash"], "index": row["index_content_hash"],
            "links": digest({"memberships": row["memberships"], "neighbors": row["neighbors"]}),
            "source": _hash(path.read_bytes()), "locators_match": True}
    return digest({"sources": evidence, "doctor_status": doctor["status"]})


def test_synthetic_ingest_reports_are_private(tmp_path, monkeypatch):
    from app.ingest.vault_alpha import (
        _append_locked_path,
        _invalid_files_log_path,
        _locked_files_log_path,
        _reset_invalid_files_log,
    )

    invalid = tmp_path / "ambient-invalid.jsonl"
    locked = tmp_path / "ambient-locked.jsonl"
    original = {name: os.environ.get(name) for name in (
        "INGEST_INVALID_REPORT_PATH", "LOCKED_FILES_LOG_PATH")}
    with monkeypatch.context() as ambient:
        ambient.setenv("INGEST_INVALID_REPORT_PATH", str(invalid))
        ambient.setenv("LOCKED_FILES_LOG_PATH", str(locked))
        # The previous fixture inherited these paths. The real report writers
        # would delete or append to the caller's files.
        invalid.write_text("invalid sentinel\n")
        locked.write_text("locked sentinel\n")
        _reset_invalid_files_log()
        _append_locked_path("synthetic.md")
        assert not invalid.exists()
        assert locked.read_text() != "locked sentinel\n"
        invalid.write_text("invalid sentinel\n")
        locked.write_text("locked sentinel\n")

        for channel in ("test", "dev"):
            root = tmp_path / channel
            with monkeypatch.context() as instance:
                _client, _headers, base, _context, artifacts, vault = _instance(root, instance, channel)
                private_invalid = _invalid_files_log_path()
                private_locked = _locked_files_log_path()
                assert private_invalid != private_locked
                assert private_invalid.parent == private_locked.parent == root
                private_invalid.write_text("private stale report\n")
                _projections(vault, artifacts, base["target_binding_id"])
                assert not private_invalid.exists()
                _append_locked_path("synthetic.md")
                assert "synthetic.md" in private_locked.read_text()
                assert invalid.read_text() == "invalid sentinel\n"
                assert locked.read_text() == "locked sentinel\n"
            assert os.environ["INGEST_INVALID_REPORT_PATH"] == str(invalid)
            assert os.environ["LOCKED_FILES_LOG_PATH"] == str(locked)
    assert {name: os.environ.get(name) for name in original} == original


def test_synthetic_product_journey(tmp_path, monkeypatch):
    started = time.monotonic()
    channel, run, output = _inputs(tmp_path)
    client, headers, base, context, artifacts, vault = _instance(tmp_path / "instance", monkeypatch, channel)
    read_id, read_path = artifacts["read"]
    edit_id, edit_path = artifacts["edit"]
    before_read, before_edit = read_path.read_bytes(), edit_path.read_bytes()
    before_projection = _projections(vault, artifacts, base["target_binding_id"])
    assert read_path.read_bytes() == before_read and edit_path.read_bytes() == before_edit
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
    projection_hash = _projections(vault, artifacts, base["target_binding_id"])
    assert projection_hash != before_projection
    assert read_path.read_bytes() == before_read and edit_path.read_bytes() == after_edit
    receipt_hash = _receipt(client, headers, reference, result)
    evidence = {"channel": channel, "run_id": run, "elapsed_seconds": time.monotonic() - started,
        "source_sha256": {"read": _hash(before_read), "edit_before": _hash(before_edit),
                          "edit_after": _hash(after_edit)},
        "receipt_ref": reference, "receipt_sha256": receipt_hash, "receipt_retrieved": True,
        "projection_sha256": projection_hash}
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(evidence, stream, sort_keys=True)


def test_synthetic_product_refusal(tmp_path, monkeypatch):
    channel, run = "test", str(uuid4())
    client, headers, base, context, artifacts, _vault = _instance(tmp_path / "instance", monkeypatch, channel)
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
