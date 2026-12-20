"""Production-near tests for the read-only VM-102 DevUI receipt adapter."""

from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.ops.test_devui_vm102_runtime_receipts import _FIRST_READ_INVALID_NESTED_FIELDS

from app.builderops.devui_receipts import (
    REQUIRED_RECEIPT_TYPES,
    Vm102ReceiptError,
    read_vm102_receipt_evidence,
    read_vm102_receipt_provider,
)


NOW = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
SOURCE_SHA = "8914d51a6551e8ebfe132c3bf1bc22a8938d7872"


def _receipt(
    receipt_type: str,
    *,
    observed_at: str = "2026-09-10T11:00:00Z",
    source_refs: list[str] | None = None,
) -> dict:
    payload = {
        "receipt_type": receipt_type,
        "receipt_version": 1,
        "target_vm": {"vmid": 102, "name": "builder-system"},
        "component_id": "devui_projection",
        "candidate_identity": {"source_sha": SOURCE_SHA},
        "source_refs": source_refs
        or ["receipt:devsystem_vm102_component_inventory.v1:" + "a" * 64],
        "observed_at": observed_at,
        "secret_material": "absent",
        "gaps": [],
        "refusals": [],
        "verdict": "pass",
    }
    unsigned = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    payload["evidence_fingerprint"] = hashlib.sha256(
        unsigned.encode("utf-8")
    ).hexdigest()
    return payload


def _write_chain(root: Path, *, observed_at: str = "2026-09-10T11:00:00Z") -> None:
    root.mkdir(parents=True, exist_ok=True)
    inventory_ref = "receipt:devsystem_vm102_component_inventory.v1:" + "a" * 64

    def source_ref(payload: dict) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"receipt:{payload['receipt_type']}:{hashlib.sha256(encoded.encode()).hexdigest()}"

    qualification = _receipt(REQUIRED_RECEIPT_TYPES[0], observed_at=observed_at, source_refs=[inventory_ref])
    qualification_ref = source_ref(qualification)
    deploy = _receipt(
        REQUIRED_RECEIPT_TYPES[1],
        observed_at=observed_at,
        source_refs=[inventory_ref, qualification_ref],
    )
    deploy_ref = source_ref(deploy)
    health = _receipt(
        REQUIRED_RECEIPT_TYPES[2],
        observed_at=observed_at,
        source_refs=[inventory_ref, deploy_ref],
    )
    for index, payload in enumerate((qualification, deploy, health)):
        (root / f"{index}-{payload['receipt_type']}.json").write_text(
            json.dumps(payload) + "\n", encoding="utf-8"
        )


def test_receipt_validation_is_platform_independent(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    code = """
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.builderops.devui_receipts import read_vm102_receipt_evidence

root = Path(sys.argv[1])
now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
valid = read_vm102_receipt_evidence(root, now=now)

broken = root.parent / "broken-receipts"
shutil.copytree(root, broken)
path = broken / "2-devsystem_vm102_health.v1.json"
payload = json.loads(path.read_text(encoding="utf-8"))
payload["verdict"] = "healthy"
path.write_text(json.dumps(payload), encoding="utf-8")
try:
    read_vm102_receipt_evidence(broken, now=now)
except Exception as exc:
    rejected = type(exc).__name__
else:
    raise AssertionError("tampered receipt was accepted")

print(json.dumps({
    "candidate_source_sha": valid["candidate_source_sha"],
    "rejected": rejected,
    "platform_probe_loaded": "app.ops.devui_vm102_runtime_receipts" in sys.modules,
}))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {
        "candidate_source_sha": SOURCE_SHA,
        "rejected": "ReceiptValidationError",
        "platform_probe_loaded": False,
    }


def test_raw_receipt_validation_honors_configured_freshness_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_chain(tmp_path, observed_at="2026-09-09T11:00:00Z")
    monkeypatch.setenv("DEVUI_VM102_RECEIPT_MAX_AGE_SECONDS", "172800")

    evidence = read_vm102_receipt_evidence(tmp_path, now=NOW)

    assert evidence["candidate_source_sha"] == SOURCE_SHA


def test_shared_prerequisite_contract_rejects_semantic_engine_collision() -> None:
    import copy

    from app.builderops.devui_receipt_contract import (
        canonical_digest,
        validate_activation_receipt,
    )
    from tests.ops.test_devui_vm102_runtime_receipts import _bundle

    activation = copy.deepcopy(_bundle()["prerequisites"]["activation"])
    activation["product_engine"]["engine_id"] = activation["dedicated_engine"]["engine_id"]
    activation["evidence_fingerprint"] = canonical_digest(
        {key: value for key, value in activation.items() if key != "evidence_fingerprint"}
    )

    with pytest.raises(Exception, match="distinct"):
        validate_activation_receipt(activation)


def test_reads_valid_vm102_qualification_deploy_health_chain(tmp_path: Path) -> None:
    _write_chain(tmp_path)

    evidence = read_vm102_receipt_evidence(tmp_path, now=NOW)

    assert evidence["target_vm"] == {"vmid": 102, "name": "builder-system"}
    assert evidence["component_id"] == "devui_projection"
    assert evidence["candidate_source_sha"] == SOURCE_SHA
    assert evidence["chain"] == "qualification→deploy→health"
    assert len(evidence["receipt_refs"]) == 3


def test_withdraws_target_or_candidate_mismatch(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    deploy_path = tmp_path / f"1-{REQUIRED_RECEIPT_TYPES[1]}.json"
    deploy = json.loads(deploy_path.read_text(encoding="utf-8"))
    deploy["target_vm"] = {"vmid": 101, "name": "wrong-host"}
    deploy_path.write_text(json.dumps(deploy), encoding="utf-8")
    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"

    deploy["target_vm"] = {"vmid": 102, "name": "builder-system"}
    deploy["candidate_identity"]["source_sha"] = "0" * 40
    deploy_path.write_text(json.dumps(deploy), encoding="utf-8")
    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"


def test_withdraws_missing_or_unavailable_receipt(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    for index, receipt_type in enumerate(REQUIRED_RECEIPT_TYPES[:2]):
        (tmp_path / f"{index}.json").write_text(
            json.dumps(_receipt(receipt_type)), encoding="utf-8"
        )
    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"
    assert read_vm102_receipt_provider(tmp_path / "missing", now=NOW)["status"] == "refused"


def test_withdraws_stale_receipt(tmp_path: Path) -> None:
    _write_chain(tmp_path, observed_at="2026-09-08T11:00:00Z")

    provider = read_vm102_receipt_provider(tmp_path, now=NOW)

    assert provider["status"] == "refused"
    assert provider["refusal"]["details"] == {"reason": "receipt-backed status withdrawn"}


def test_withdraws_unlinked_receipt(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    path = tmp_path / f"0-{REQUIRED_RECEIPT_TYPES[0]}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["source_refs"] = []
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(Vm102ReceiptError):
        read_vm102_receipt_evidence(tmp_path, now=NOW)


def test_withdraws_tampered_evidence_fingerprint(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    path = tmp_path / f"2-{REQUIRED_RECEIPT_TYPES[2]}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["verdict"] = "healthy"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"


def test_withdraws_missing_or_blocking_gaps_or_refusals(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    path = tmp_path / f"2-{REQUIRED_RECEIPT_TYPES[2]}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))

    payload.pop("gaps")
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"

    payload["gaps"] = []
    payload["refusals"] = ["deployment_not_proven"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"


def test_accepts_first_deployment_no_baseline_refusal(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    deploy_path = tmp_path / f"1-{REQUIRED_RECEIPT_TYPES[1]}.json"
    deploy = json.loads(deploy_path.read_text(encoding="utf-8"))
    deploy["rollback_baseline_state"] = "no_baseline"
    deploy["refusals"] = ["no_compatible_baseline"]
    unsigned = {key: value for key, value in deploy.items() if key != "evidence_fingerprint"}
    deploy["evidence_fingerprint"] = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    deploy_path.write_text(json.dumps(deploy), encoding="utf-8")

    health_path = tmp_path / f"2-{REQUIRED_RECEIPT_TYPES[2]}.json"
    health = json.loads(health_path.read_text(encoding="utf-8"))
    deploy_digest = hashlib.sha256(
        json.dumps(deploy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    health["source_refs"][-1] = f"receipt:{deploy['receipt_type']}:{deploy_digest}"
    unsigned = {key: value for key, value in health.items() if key != "evidence_fingerprint"}
    health["evidence_fingerprint"] = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    health_path.write_text(json.dumps(health), encoding="utf-8")

    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "available"


def test_withdraws_first_deployment_with_previous_identity(tmp_path: Path) -> None:
    _write_chain(tmp_path)
    deploy_path = tmp_path / f"1-{REQUIRED_RECEIPT_TYPES[1]}.json"
    deploy = json.loads(deploy_path.read_text(encoding="utf-8"))
    deploy["rollback_baseline_state"] = "no_baseline"
    deploy["refusals"] = ["no_compatible_baseline"]
    deploy["previous_source_sha"] = SOURCE_SHA
    unsigned = {key: value for key, value in deploy.items() if key != "evidence_fingerprint"}
    deploy["evidence_fingerprint"] = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    deploy_path.write_text(json.dumps(deploy), encoding="utf-8")

    assert read_vm102_receipt_provider(tmp_path, now=NOW)["status"] == "refused"


def test_first_read_requires_packaged_root_builder_instructions(tmp_path: Path) -> None:
    import copy

    root = Path(__file__).resolve().parents[2]
    assert "COPY AGENTS.md /devui-candidate/AGENTS.md" in (
        root / "Dockerfile.builderops"
    ).read_text(encoding="utf-8")
    assert "!AGENTS.md" in (root / "Dockerfile.builderops.dockerignore").read_text(
        encoding="utf-8"
    )

    from app.builderops.devui_receipts import read_first_read_observation_provider
    from app.ops.devui_vm102_runtime_receipts import build_first_read_observation, canonical_digest
    from tests.ops.test_devui_vm102_runtime_receipts import _first_read_inputs

    inputs = _first_read_inputs("- `docs/AGENT_ISSUE_DISPATCHER.md`\n- `AGENTS.md`")
    inputs["evidence"]["installed"]["documents"]["AGENTS.md"] = "d" * 64
    inputs["evidence"]["journey"]["inspected_documents"].append("AGENTS.md")
    inputs["evidence"]["owner"]["journey_sha256"] = canonical_digest(inputs["evidence"]["journey"])
    receipt = build_first_read_observation(**inputs)
    assert receipt["verdict"] == "pass"

    folder = tmp_path / "first-read"
    folder.mkdir()
    (folder / "observation.json").write_text(json.dumps(receipt), encoding="utf-8")
    (folder / "inputs.json").write_text(json.dumps(inputs), encoding="utf-8")
    identity = {
        key: copy.deepcopy(receipt[key])
        for key in ("candidate_identity", "origin", "repository", "source", "assets", "documents")
    }
    issue = inputs["evidence"]["github"]["payload"]
    task = inputs["evidence"]["task"]["payload"]

    def source_reader(_binding):
        return {
            "issue": issue,
            "task": task,
            "authority_epoch": inputs["evidence"]["source"]["authority_epoch"],
        }

    def read() -> dict:
        return read_first_read_observation_provider(
            tmp_path,
            listener_identity=identity,
            source_reader=source_reader,
        )

    assert read()["status"] == "available"
    for mutation in (
        lambda broken: broken["evidence"]["installed"]["documents"].pop("AGENTS.md"),
        lambda broken: broken["evidence"]["installed"]["documents"].__setitem__("AGENTS.md", "e" * 64),
        lambda broken: broken["evidence"]["journey"]["inspected_documents"].remove("AGENTS.md"),
    ):
        broken = copy.deepcopy(inputs)
        mutation(broken)
        (folder / "inputs.json").write_text(json.dumps(broken), encoding="utf-8")
        assert read()["status"] == "refused"
@pytest.mark.parametrize("nested_failure", [None, "valid_api_key", "receipt_epoch", "receipt_version", "listener_epoch", *_FIRST_READ_INVALID_NESTED_FIELDS])
def test_first_read_reader_revalidates_retained_inputs(tmp_path, nested_failure):
    import copy
    import json
    from app.builderops.devui_receipts import read_first_read_observation_provider
    from app.ops.devui_vm102_runtime_receipts import build_first_read_observation
    from tests.ops.test_devui_vm102_runtime_receipts import _first_read_inputs, _first_read_nested_mutation, _first_read_rebind_retained_hashes

    inputs = _first_read_inputs()
    receipt = build_first_read_observation(**inputs)
    folder = tmp_path / "first-read"
    folder.mkdir()
    (folder / "inputs.json").write_text(json.dumps(inputs))
    path = folder / "observation.json"
    path.write_text(json.dumps(receipt))
    identity = copy.deepcopy({"candidate_identity": receipt["candidate_identity"], "origin": receipt["origin"],
                "repository": receipt["repository"], "source": receipt["source"],
                "assets": receipt["assets"], "documents": receipt["documents"]})
    reads = []
    def source_read(binding):
        reads.append(binding)
        return {"issue": inputs["evidence"]["github"]["payload"], "task": inputs["evidence"]["task"]["payload"],
                "authority_epoch": inputs["evidence"]["source"]["authority_epoch"]}

    def read():
        return read_first_read_observation_provider(tmp_path, listener_identity=identity, source_reader=source_read)

    assert read()["status"] == "available"
    assert read()["status"] == "available" and len(reads) == 2
    if nested_failure in {"receipt_epoch", "receipt_version", "listener_epoch"}:
        good_receipt, good_identity = copy.deepcopy(receipt), copy.deepcopy(identity)
        if nested_failure == "receipt_epoch":
            receipt["source"]["authority_epoch"] = float(receipt["source"]["authority_epoch"])
        elif nested_failure == "receipt_version":
            receipt["receipt_version"] = float(receipt["receipt_version"])
        else:
            identity["source"]["authority_epoch"] = True
        path.write_text(json.dumps(receipt))
        assert read()["status"] == "refused"
        receipt, identity = good_receipt, good_identity
        path.write_text(json.dumps(receipt))
        assert read()["status"] == "available"
        return
    if nested_failure is not None:
        good_inputs, good_receipt = copy.deepcopy(inputs), copy.deepcopy(receipt)
        change = (("exchange", "request", "idempotency_key"), "  ") if nested_failure == "valid_api_key" else _FIRST_READ_INVALID_NESTED_FIELDS[nested_failure]
        _first_read_nested_mutation(inputs, *change)
        _first_read_rebind_retained_hashes(receipt, inputs)
        (folder / "inputs.json").write_text(json.dumps(inputs))
        path.write_text(json.dumps(receipt))
        assert read()["status"] == ("available" if nested_failure == "valid_api_key" else "refused")
        inputs, receipt = good_inputs, good_receipt
        (folder / "inputs.json").write_text(json.dumps(inputs))
        path.write_text(json.dumps(receipt))
        assert read()["status"] == "available"
        return
    row = inputs["evidence"]["task"]["payload"]
    original_payload = row["payload"]
    row["payload"] = {**original_payload, "issue_number": 501.0}
    assert read()["status"] == "refused"
    row["payload"] = original_payload
    assert read()["status"] == "available"
    path.unlink()
    assert read()["status"] == "refused"
    path.write_text(json.dumps(receipt))
    broken = copy.deepcopy(inputs)
    broken["evidence"]["source"]["authority_epoch"] += 1
    (folder / "inputs.json").write_text(json.dumps(broken))
    assert read()["status"] == "refused"
    (folder / "inputs.json").write_text(json.dumps(inputs))
    identity["origin"] = "http://localhost:8113"
    assert read()["status"] == "refused"
    identity["origin"] = receipt["origin"]
    inputs["evidence"]["github"]["payload"]["body"] += "source drift"
    assert read()["status"] == "refused"
