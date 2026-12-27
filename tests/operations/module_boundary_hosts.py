"""Coordinate the per-host disposable Product acceptance profile."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
from time import time
from typing import Any
from uuid import UUID, uuid4

from app.ops.operations_acceptance import OperationsAcceptanceRefusal, digest, write_private
from tests.operations import module_boundary_acceptance as acceptance
from tests.operations.module_boundary_host_reader import LAUNCH, host_binding, synthetic_run
from tests.operations.module_boundary_host_transport import SCHEMA, arguments, host_transport
from tests.operations.module_boundary_split import private_run_lock

PROGRESS = "module-boundary-host-progress.v1"


def require_synthetic(proof: dict[str, Any], identity: dict[str, Any], run: str, channel: str) -> None:
    try:
        result = proof["result"]
        expected_run = synthetic_run(run, channel)
        hashes = result["source_sha256"]
        if (set(proof) != {"status", "source_sha", "resource_tree", "image_id", "isolation",
                           "result", "junit_sha256", "started_at", "finished_at"}
            or proof["status"] != "SYNTHETIC_PASS" or proof["source_sha"] != identity["source_sha"]
            or proof["resource_tree"] != identity["resource_tree"] or proof["image_id"] != identity["api_image_id"]
            or proof["isolation"] != "network-none-readonly-tmpfs"
            or set(result) != {"channel", "run_id", "elapsed_seconds", "source_sha256", "receipt_ref",
                               "receipt_sha256", "receipt_retrieved", "projection_sha256"}
            or result["channel"] != channel or result["run_id"] != expected_run
            or result["receipt_ref"] != expected_run + "-update" or result["receipt_retrieved"] is not True
            or set(hashes) != {"read", "edit_before", "edit_after"}
            or len(set(hashes.values())) != 3
            or any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in
                   (*hashes.values(), result["receipt_sha256"], result["projection_sha256"], proof["junit_sha256"]))
            or not math.isfinite(result["elapsed_seconds"]) or result["elapsed_seconds"] <= 0
            or not math.isfinite(proof["started_at"]) or not math.isfinite(proof["finished_at"])
            or proof["finished_at"] < proof["started_at"]):
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise OperationsAcceptanceRefusal("host_synthetic_unqualified") from None


def qualified_response(row: dict[str, Any], channel: str, operation: str, run: str,
                       revision: str, stage: str, binding: str) -> dict[str, Any]:
    """Reject crossed, incomplete or stale responses before using their proof."""
    from app.ops.operations_acceptance import require_identity

    try:
        expected = {"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
                    "revision": revision, "stage": stage, "binding": binding, "status": "qualified"}
        if set(row) != set(expected) | {"identity", "pg", "launch", "proof"} or any(
            row[key] != value for key, value in expected.items()
        ):
            raise ValueError()
        identity, pg, launch = row["identity"], row["pg"], row["launch"]
        require_identity(identity, channel=channel)
        if (identity["source_sha"] != revision or identity["operation_id"] != operation
            or identity["execution_kind"] != "deployed" or pg["source_sha"] != revision
            or pg["image_digest"] != identity["image_digest"] or pg["resource_tree"] != identity["resource_tree"]
            or pg["app_image_id"] != identity["api_image_id"] or not pg["report_hash"]
            or not isinstance(pg["selected"], int) or pg["selected"] <= 0 or pg["passed"] != pg["selected"]
            or set(launch) != set(LAUNCH)):
            raise ValueError()
        for name, (commit, blob) in LAUNCH.items():
            entry = launch[name]
            if (set(entry) != {"commit", "blob", "sha256"} or entry["commit"] != commit
                or entry["blob"] != blob or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None):
                raise ValueError()
        qualified = host_binding(identity, pg, launch)
        if ((stage == "observe" and binding != qualified)
            or (stage in ("isolate", "synthetic") and
                binding[(0 if channel == "test" else 64):(64 if channel == "test" else 128)] != qualified)):
            raise ValueError()
        proof = row["proof"]
        if stage == "qualify" and proof is not None:
            raise ValueError()
        if stage == "observe" and proof != {"kind": "running_services", "identity_sha256": digest(identity),
                                             "launch_sha256": digest(launch)}:
            raise ValueError()
        if stage == "isolate":
            acceptance.require_isolated_evidence(proof, identity)
            if any(not isinstance(case.get("seconds"), (int, float))
                   or not math.isfinite(case["seconds"]) or case["seconds"] < 0
                   for case in proof["cases"].values()):
                raise ValueError()
        if stage == "synthetic":
            require_synthetic(proof, identity, run, channel)
        return row
    except (KeyError, TypeError, ValueError, AttributeError):
        raise OperationsAcceptanceRefusal("host_pair_unqualified") from None


def run_hosts(test_operation: str, dev_operation: str, root: Path, output: Path, *,
              resume: bool = False) -> dict[str, Any]:
    """Qualify both hosts, execute separate disposable journeys, then requalify."""
    acceptance.require_private_destination(output)
    revision = acceptance.git_read(root, "rev-parse", "HEAD")
    tree = acceptance.require_local_candidate(root, revision)
    operations = {"test": test_operation, "dev": dev_operation}
    for channel, operation in operations.items():
        arguments(channel, operation, str(uuid4()), revision, "qualify", "none")
    if test_operation == dev_operation:
        raise OperationsAcceptanceRefusal("host_pair_unqualified")
    progress = output.with_name(output.name + ".progress")
    with private_run_lock(output):
        acceptance.require_private_destination(output)
        predecessor = None
        if resume:
            from app.ops.operations_acceptance import read_private
            previous = read_private(progress)
            if (previous.get("schema") != PROGRESS or previous.get("destination_sha256") != digest(str(output))
                or previous.get("revision") != revision or previous.get("tree") != tree
                or previous.get("operations") != operations or previous.get("in_flight") is not None
                or previous.get("phase") not in ("qualified", "isolated", "test_synthetic", "dev_synthetic",
                                                "test_observed", "dev_observed", "complete")):
                raise OperationsAcceptanceRefusal("partial_run_requires_native_reconciliation")
            try:
                if str(UUID(previous["run"])) != previous["run"]:
                    raise ValueError()
            except (KeyError, ValueError, TypeError, AttributeError):
                raise OperationsAcceptanceRefusal("partial_run_requires_native_reconciliation") from None
            predecessor = {"run": previous["run"], "progress_sha256": digest(previous)}
        run = str(uuid4())
        started = time()
        state = {"schema": PROGRESS, "destination_sha256": digest(str(output)), "revision": revision,
                 "tree": tree, "operations": operations, "run": run, "in_flight": None,
                 "phase": "qualified", "predecessor": predecessor}
        def request(channel: str, stage: str, binding: str = "none") -> dict[str, Any]:
            operation = operations[channel]
            row = host_transport(channel, operation, run, revision, stage, binding)
            return qualified_response(row, channel, operation, run, revision, stage, binding)
        qualifications = {channel: request(channel, "qualify") for channel in operations}
        acceptance.require_channel_pair(qualifications["test"]["identity"], qualifications["dev"]["identity"])
        if qualifications["test"]["launch"] != qualifications["dev"]["launch"]:
            raise OperationsAcceptanceRefusal("host_pair_unqualified")
        bindings = {channel: host_binding(row["identity"], row["pg"], row["launch"])
                    for channel, row in qualifications.items()}
        state["bindings"] = bindings
        write_private(progress, state, create=not resume)
        def transition(in_flight: str | None, phase: str | None = None) -> None:
            state["in_flight"] = in_flight
            if phase:
                state["phase"] = phase
            write_private(progress, state)
        def same(channel: str, row: dict[str, Any]) -> None:
            if host_binding(row["identity"], row["pg"], row["launch"]) != bindings[channel]:
                raise OperationsAcceptanceRefusal("host_qualification_changed")
        combined = bindings["test"] + bindings["dev"]
        transition("isolated:test")
        isolated_row = request("test", "isolate", combined)
        same("test", isolated_row)
        isolated = isolated_row["proof"]
        transition(None, "isolated")
        synthetic = {}
        for channel in operations:
            transition("synthetic:" + channel)
            row = request(channel, "synthetic", combined)
            same(channel, row)
            synthetic[channel] = row["proof"]
            transition(None, channel + "_synthetic")
        if (synthetic["test"]["result"]["receipt_ref"] == synthetic["dev"]["result"]["receipt_ref"]
            or synthetic["test"]["result"]["receipt_sha256"] == synthetic["dev"]["result"]["receipt_sha256"]):
            raise OperationsAcceptanceRefusal("host_pair_unqualified")
        direct = {}
        for channel in operations:
            transition("observe:" + channel)
            row = request(channel, "observe", bindings[channel])
            same(channel, row)
            direct[channel] = row["proof"]
            transition(None, channel + "_observed")
        for channel in operations:
            same(channel, request(channel, "qualify"))
        acceptance.require_local_candidate(root, revision, tree)
        result = {"schema": "module-boundary-host-acceptance.v1", "status": "PASS", "run": run,
            "predecessor": predecessor, "revision": revision, "tree": tree, "started_at": started,
            "finished_at": time(), "identities": {c: r["identity"] for c, r in qualifications.items()},
            "original_native_pg": {c: r["pg"] for c, r in qualifications.items()},
            "installed_launch": {c: r["launch"] for c, r in qualifications.items()},
            "direct_running": direct, "synthetic": synthetic, "test_isolated": isolated, "source_replays": 0}
        write_private(output, result, create=True)
        transition(None, "complete")
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-operation", required=True)
    parser.add_argument("--dev-operation", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    try:
        result = run_hosts(args.test_operation, args.dev_operation, Path(__file__).resolve().parents[2],
                           args.output, resume=args.resume)
        print(json.dumps({"status": result["status"], "receipt_sha256": digest(result)}))
        return 0
    except Exception as exc:
        reason = exc.reason if isinstance(exc, OperationsAcceptanceRefusal) else "host_native_unqualified"
        # Only known refusal codes are emitted; no host output or exception text.
        from tests.operations.module_boundary_host_transport import HOST_FAILURES
        allowed = HOST_FAILURES | {"private_output_required", "private_run_already_active",
                                  "partial_run_requires_native_reconciliation", "native_route_arguments_invalid",
                                  "native_route_unavailable_or_unqualified", "same_candidate_dev_required",
                                  "candidate_or_separate_sdk_unqualified", "isolated_inventory_incomplete"}
        print(json.dumps({"status": "BLOCKED", "reason": reason if reason in allowed else "host_native_unqualified"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
