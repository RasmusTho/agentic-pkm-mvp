"""Read-only, candidate-bound module boundary acceptance for TEST and DEV.

Existing native operations receipts qualify each synthetic binding independently.
This runner never creates bindings, alters lifecycle/host policy, or issues a
source operation. Missing native authority remains an explicit blocked scenario.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from time import time
from typing import Any
from urllib.parse import quote

import httpx

from app.ops.native_operations_acceptance_runner import NativeChannel, SDK_PYTHON
from app.ops.operations_acceptance import (
    OperationsAcceptanceRefusal, digest, produce_receipt, read_original_test_receipt,
    read_private, require_identity, write_private,
)

SCENARIOS = (
    "scoped_visibility_and_freshness", "rebind_or_drain_failure",
    "retained_metadata_and_receipts", "host_refusal_before_archive",
    "disabled_builder_tooling",
)
CANDIDATE_FIELDS = (
    "source_sha", "image_digest", "resource_tree", "resource_hashes",
    "producer_hashes", "sidecar", "execution_kind",
)
PROCESS_FIELDS = ("api_container_id", "ui_container_id", "api_image_id", "ui_image_id")
UNAVAILABLE = {
    "rebind_or_drain_failure": "separate_native_lifecycle_authority_and_original_failure_receipt_required",
    "host_refusal_before_archive": "separate_host_refusal_evidence_required",
    "disabled_builder_tooling": "deployed_product_consumer_evidence_required",
}


def require_same_candidate(identity: dict[str, Any], current: dict[str, Any], channel: str) -> None:
    require_identity(identity, channel=channel)
    require_identity(current, channel=channel)
    if (identity["execution_kind"] != "deployed" or current["execution_kind"] != "deployed"
        or any(identity.get(key) != current.get(key) for key in (*CANDIDATE_FIELDS, *PROCESS_FIELDS))):
        raise OperationsAcceptanceRefusal("running_candidate_or_process_mismatch")


def require_producer(root: Path, revision: str) -> None:
    """Bind the executing Builder entrypoint to the immutable candidate."""
    path = Path(__file__).resolve().relative_to(root.resolve()).as_posix()
    try:
        original = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(root), "show", revision + ":" + path],
            capture_output=True, check=True, timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise OperationsAcceptanceRefusal("acceptance_producer_unqualified") from None
    if hashlib.sha256(original).digest() != hashlib.sha256(Path(__file__).read_bytes()).digest():
        raise OperationsAcceptanceRefusal("acceptance_producer_changed")


def read_dev_receipt(path: Path, test_receipt: dict[str, Any]) -> dict[str, Any]:
    original = read_private(path)
    try:
        if original["binding"]["identity"]["channel"] != "dev":
            raise ValueError()
        checked = produce_receipt(original["binding"], original["observations"], path.parent,
            started_at=original["started_at"], finished_at=original["finished_at"],
            test_receipt=test_receipt)
        if checked != original:
            raise ValueError()
        return checked
    except (KeyError, TypeError, ValueError):
        raise OperationsAcceptanceRefusal("original_dev_receipt_unqualified") from None


def source_evidence(receipt: dict[str, Any], role: str) -> dict[str, Any]:
    try:
        binding = receipt["binding"]
        source = binding["source_inventory"][role]
        observation = next(row for row in receipt["observations"] if row["id"] == "source_store_index_links")
        row = observation["proof"]["sources"][role]
        if (row["artifact_id"] != source["artifact_id"] or row["path"] != source["path"]
            or not all(row.get(key) is True for key in (
                "source_store_match", "store_index_match", "store_locator_match",
                "index_locator_match", "link_read_checked"))
            or not row.get("source_sha256")):
            raise ValueError()
        return row
    except (KeyError, TypeError, StopIteration, ValueError):
        raise OperationsAcceptanceRefusal("original_scoped_projection_unqualified") from None


def require_bindings(receipts: list[dict[str, Any]], current: dict[str, Any], channel: str) -> None:
    if len(receipts) != (2 if channel == "test" else 1):
        raise OperationsAcceptanceRefusal("independent_binding_receipts_required")
    bindings = []
    for receipt in receipts:
        if receipt.get("status") != "PASS":
            raise OperationsAcceptanceRefusal("deployed_original_receipt_required")
        binding = receipt["binding"]
        require_same_candidate(binding["identity"], current, channel)
        source_evidence(receipt, "read")
        source_evidence(receipt, "edit")
        if not all(binding.get(key) for key in ("binding_id", "principal_id", "instance_identity")):
            raise OperationsAcceptanceRefusal("original_synthetic_scope_missing")
        bindings.append(binding)
    if channel == "test" and (
        bindings[0]["binding_id"] == bindings[1]["binding_id"]
        or bindings[0]["principal_id"] != bindings[1]["principal_id"]
        or bindings[0]["instance_identity"] != bindings[1]["instance_identity"]
    ):
        raise OperationsAcceptanceRefusal("independent_same_instance_bindings_required")


def scoped_sources(client: Any, receipt: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Read only the exact independently qualified synthetic source identities."""
    binding = receipt["binding"]
    issued = client.post("/api/companion/active-context/selection",
                         json={"vault_binding_ids": [binding["binding_id"]]})
    if issued.status_code != 201:
        raise OperationsAcceptanceRefusal("native_selection_refused")
    selected = issued.json()
    context = selected["context"]
    if (context.get("principal_id") != binding["principal_id"]
        or context.get("instance_identity") != binding["instance_identity"]
        or context.get("vault_binding_ids") != [binding["binding_id"]]):
        raise OperationsAcceptanceRefusal("native_selection_scope_mismatch")
    headers = {"X-Active-Context-Session": selected["context_selection_id"]}
    result = {}
    for role in ("read", "edit"):
        expected = source_evidence(receipt, role)
        command = {
            "operation_id": "artifact.read",
            "request_id": "module-boundary-read:" + binding["identity"]["operation_id"] + ":" + role,
            "active_context_ref": context["context_id"], "vault_generation": str(context["generation"]),
            "target_binding_id": binding["binding_id"], "arguments": {},
            "targets": [{"artifact_id": expected["artifact_id"]}],
        }
        response = client.post("/api/operations", json=command, headers=headers)
        if response.status_code != 200:
            raise OperationsAcceptanceRefusal("scoped_read_refused")
        outcome = response.json()
        items = outcome.get("items", [])
        if outcome.get("status") != "succeeded" or len(items) != 1:
            raise OperationsAcceptanceRefusal("scoped_read_unavailable")
        payload = items[0].get("payload", {})
        scope = payload.get("vault_context", {})
        freshness = payload.get("freshness", {})
        body = payload.get("body")
        if (items[0].get("resource_id") != expected["artifact_id"]
            or payload.get("current_locator") != expected["path"]
            or scope.get("vault_binding_id") != binding["binding_id"]
            or scope.get("context_id") != context["context_id"]
            or scope.get("context_generation") != context["generation"]
            or freshness.get("state") != "source_read"
            or freshness.get("context_generation") != context["generation"]
            or not isinstance(body, str)
            or hashlib.sha256(body.encode()).hexdigest() != expected["source_sha256"]):
            raise OperationsAcceptanceRefusal("scoped_source_or_freshness_mismatch")
        result[role] = {"artifact_id": expected["artifact_id"], "source_sha256": expected["source_sha256"],
                        "context_generation": context["generation"]}
    return result, headers


def scoped_read(client: Any, receipt: dict[str, Any], channel: str) -> dict[str, Any]:
    result, headers = scoped_sources(client, receipt)
    binding = receipt["binding"]
    # Re-read the original committed receipt under the current authority.
    # A missing or differently scoped receipt is never retried as a write.
    name = "operation_receipt_parity" if channel == "test" else "dev_operation_receipt"
    parity = next(row["proof"] for row in receipt["observations"] if row["id"] == name)
    if channel == "test":
        parity = parity["receipts"]["edit"]
    original = parity.get("native")
    if (not original or original != parity.get("sdk") or original != parity.get("http")
        or (original.get("receipt") or {}).get("status") != "committed"
        or original.get("operation_id") != "artifact.update"
        or result["edit"]["source_sha256"] == binding["source_inventory"]["edit"]["seed_sha256"]):
        raise OperationsAcceptanceRefusal("retained_receipt_parity_mismatch")
    reference = original.get("request_id")
    if not isinstance(reference, str) or not reference:
        raise OperationsAcceptanceRefusal("retained_receipt_reference_missing")
    response = client.get("/api/operations/receipts/" + quote(reference, safe=""), headers=headers)
    if response.status_code != 200 or response.json() != original:
        raise OperationsAcceptanceRefusal("retained_receipt_unavailable")
    result["edit_receipt_sha256"] = digest(original)
    return result


def run(test_operation: str, dev_operation: str, test_paths: list[Path], dev_path: Path) -> dict[str, Any]:
    """Qualify all input evidence before opening any Product session."""
    started = time()
    test_native, dev_native = NativeChannel("test", test_operation), NativeChannel("dev", dev_operation)
    test_root, test_identity = test_native.candidate_identity()
    dev_root, dev_identity = dev_native.candidate_identity()
    require_producer(test_root, test_identity["source_sha"])
    require_producer(dev_root, dev_identity["source_sha"])
    if any(test_identity.get(key) != dev_identity.get(key) for key in CANDIDATE_FIELDS):
        raise OperationsAcceptanceRefusal("same_candidate_dev_required")
    tests = [read_original_test_receipt(path) for path in test_paths]
    require_bindings(tests, test_identity, "test")
    dev = read_dev_receipt(dev_path, tests[0])
    require_bindings([dev], dev_identity, "dev")
    if any(dev["binding"]["identity"].get(key) != test_identity.get(key) for key in CANDIDATE_FIELDS):
        raise OperationsAcceptanceRefusal("same_candidate_dev_required")
    # Original receipts alone cannot establish that the current binding is
    # still synthetic. The existing native probe revalidates the live fixture,
    # principal and registry without preparing or renewing any authority.
    # Check every binding before opening any Product session.
    for channel, native, identity, receipts in (
        ("test", test_native, test_identity, tests),
        ("dev", dev_native, dev_identity, [dev]),
    ):
        native.identity = identity
        observed = native.observe()
        if any(observed.get("binding") != receipt["binding"] for receipt in receipts):
            raise OperationsAcceptanceRefusal("current_native_synthetic_binding_unqualified")
        for receipt in receipts:
            for role in ("read", "edit"):
                expected = source_evidence(receipt, role)
                actual = observed.get("sources", {}).get(role, {})
                if any(actual.get(key) != expected.get(key) for key in ("artifact_id", "path", "source_sha256")):
                    raise OperationsAcceptanceRefusal("current_native_source_unqualified")
    observations: dict[str, Any] = {}
    for channel, native, identity, receipts, port in (
        ("test", test_native, test_identity, tests, 18002),
        ("dev", dev_native, dev_identity, [dev], 18001),
    ):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False,
                          follow_redirects=False) as client:
            rows = []
            for receipt in receipts:
                _, latest = native.candidate_identity()
                require_same_candidate(identity, latest, channel)
                rows.append(scoped_read(client, receipt, channel))
            _, latest = native.candidate_identity()
            require_same_candidate(identity, latest, channel)
            observations[channel] = rows
    return {
        "schema": "module-boundary-acceptance.v1", "status": "BLOCKED",
        "candidate": {key: test_identity[key] for key in CANDIDATE_FIELDS},
        "test_identity": test_identity, "dev_identity": dev_identity,
        "original_receipt_sha256": [digest(row) for row in (*tests, dev)],
        "scoped_observations": observations,
        "scenarios": {
            name: ({"status": "passed", "evidence": "scoped_observations"}
                   if name in {"scoped_visibility_and_freshness", "retained_metadata_and_receipts"}
                   else {"status": "blocked", "reason": UNAVAILABLE[name]})
            for name in SCENARIOS
        },
        "started_at": started, "finished_at": time(), "source_replays": 0,
    }


def main() -> int:
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-operation", required=True)
    parser.add_argument("--dev-operation", required=True)
    parser.add_argument("--test-receipt", type=Path, action="append", required=True)
    parser.add_argument("--dev-receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if Path(sys.executable).absolute() != SDK_PYTHON.absolute():
            raise OperationsAcceptanceRefusal("qualified_external_runtime_required")
        private_root = Path("/var/lib/yggdrasil/bws-deploy/operations-acceptance-results")
        if any(not path.is_absolute() or ".." in path.parts or not path.is_relative_to(private_root)
               for path in (*args.test_receipt, args.dev_receipt, args.output)):
            raise OperationsAcceptanceRefusal("private_native_artifact_path_required")
        result = run(args.test_operation, args.dev_operation, args.test_receipt, args.dev_receipt)
        write_private(args.output, result, create=True)
        print(json.dumps({"status": result["status"], "receipt_sha256": digest(result)}))
        return 1
    except Exception as exc:
        reason = exc.reason if isinstance(exc, OperationsAcceptanceRefusal) else "native_prerequisite_unavailable"
        print(json.dumps({"status": "BLOCKED", "reason": reason}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
