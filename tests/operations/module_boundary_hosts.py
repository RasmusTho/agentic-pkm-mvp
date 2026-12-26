"""Per-host disposable Product acceptance; never opens a shared Product binding."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from time import time
from typing import Any
from uuid import UUID, uuid4, uuid5

from app.ops.native_operations_acceptance_runner import NativeChannel, PRODUCERS, command
from app.ops.operations_acceptance import OperationsAcceptanceRefusal, digest, write_private
from tests.operations import module_boundary_acceptance as acceptance
from tests.operations.module_boundary_host_transport import SCHEMA, arguments, host_transport
from tests.operations.module_boundary_split import private_run_lock

PINNED_ROOT = "a73d399a334308ddd99cfbe111c70af6be5ba9a7"
LAUNCH = {
    "Dockerfile": (PINNED_ROOT, "d204ad2c24c47c2b5378f6a17345384ad6d4fa05"),
    "docker-compose.yaml": ("03a8ce561753633544608170732ba37e6fa5f1b7",
                            "a5a1bb40a88430c00f05b633d5cfca29db8bdb7b"),
}
PROGRESS = "module-boundary-host-progress.v1"
SYNTHETIC_NODE = "tests/operations/test_module_boundary_synthetic.py::test_synthetic_product_journey"


def trusted_bytes(root: Path, name: str) -> bytes:
    """Read only root-owned, nonwritable, unlinked installed producer files."""
    path = root / name
    try:
        if not root.is_absolute() or path.resolve() != path or not path.is_relative_to(root):
            raise ValueError()
        for parent in path.parents:
            info = parent.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError()
            if parent == root:
                break
        else:
            raise ValueError()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > 16 * 1024 * 1024):
                raise ValueError()
            return stream.read()
    except (OSError, ValueError):
        raise OperationsAcceptanceRefusal("host_producer_unqualified") from None


def installed_launch(root: Path) -> dict[str, Any]:
    """Qualify the two exact installed launch files independently of the image."""
    try:
        if acceptance.git_read(root, "rev-parse", "HEAD") != PINNED_ROOT:
            raise ValueError()
        result = {}
        for name, (commit, oid) in LAUNCH.items():
            if acceptance.git_read(root, "rev-parse", commit + ":" + name) != oid:
                raise ValueError()
            data = trusted_bytes(root, name)
            if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != oid:
                raise ValueError()
            result[name] = {"commit": commit, "blob": oid, "sha256": hashlib.sha256(data).hexdigest()}
        return result
    except (OSError, ValueError, OperationsAcceptanceRefusal):
        raise OperationsAcceptanceRefusal("host_launch_unqualified") from None


class HostChannel(NativeChannel):
    """Native readers with a separately attested installed launch provenance.

    No native admission or binding is prepared, altered or queried. All other
    producers retain exact installed-to-candidate equality.
    """
    def __init__(self, channel: str, operation_id: str, snapshot: Path) -> None:
        super().__init__(channel, operation_id)
        self.snapshot = snapshot

    def _resources(self, root: Path, revision: str) -> tuple[dict[str, str], dict[str, str]]:
        installed_launch(root)
        resources, producers = super()._resources(self.snapshot, revision)
        for name in PRODUCERS:
            if name not in LAUNCH and hashlib.sha256(trusted_bytes(root, name)).hexdigest() != producers[name]:
                raise OperationsAcceptanceRefusal("host_producer_unqualified")
        return resources, producers

    def _qualified_running(self, root: Path, revision: str, image_digest: str,
                           receipt: dict[str, Any]) -> dict[str, Any]:
        installed_launch(root)
        running = self._running(revision, image_digest)
        import yaml
        compose = yaml.safe_load(trusted_bytes(root, "docker-compose.yaml"))
        expected = [item.replace("$$", "$") for item in compose["services"]["api"]["command"]]
        if (running["api"]["Config"].get("Cmd") != expected
            or running["api"]["Config"].get("WorkingDir") != "/app"
            or running["companion-ui"]["Config"].get("WorkingDir") != "/app/companion-ui/companion-app"
            or running["api"]["Image"] != receipt["pg_acceptance"]["app_image_id"]):
            raise OperationsAcceptanceRefusal("actual_native_program_or_image_mismatch")
        return running


def qualify_host(channel: str, operation: str, revision: str, root: Path,
                 snapshot: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Read original committed PG and current process facts without Product data."""
    acceptance.require_local_candidate(snapshot, revision)
    launch = installed_launch(root)
    native = HostChannel(channel, operation, snapshot)
    native_root, identity = native.candidate_identity()
    if native_root != root or identity["source_sha"] != revision or identity["execution_kind"] != "deployed":
        raise OperationsAcceptanceRefusal("host_native_unqualified")
    pg = acceptance.existing_pg_evidence(native, identity)
    if installed_launch(root) != launch:
        raise OperationsAcceptanceRefusal("host_qualification_changed")
    return identity, pg, launch


def host_binding(identity: dict[str, Any], pg: dict[str, Any], launch: dict[str, Any]) -> str:
    return digest({"identity": identity, "pg": pg, "launch": launch})


def synthetic_run(run: str, channel: str) -> str:
    return str(uuid5(UUID(run), "module-boundary-synthetic:" + channel))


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


SYNTHETIC_PROGRAM = r"""
import hashlib, json, os, pathlib, re, sys, xml.etree.ElementTree as ET
manifest = json.load(sys.stdin)
def verify():
    for name, expected in manifest["resource_hashes"].items():
        for root in (pathlib.Path("/app"), pathlib.Path("/candidate")):
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError()
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError()
    for name, expected in manifest["producer_hashes"].items():
        with (pathlib.Path("/candidate") / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError()
verify()
channel, run = manifest["channel"], manifest["run"]
os.environ.update({"YGG_SYNTHETIC_CHANNEL": channel, "YGG_SYNTHETIC_RUN_ID": run,
                   "YGG_SYNTHETIC_RESULT": "/tmp/module-boundary-product.json"})
os.chdir("/tmp")
sys.path[:0] = ["/candidate", "/app"]
import app
if not pathlib.Path(app.__file__).is_relative_to("/candidate"):
    raise ValueError()
import pytest
code = pytest.main(["-p", "pytest_asyncio.plugin", "-p", "anyio.pytest_plugin", "--import-mode=importlib",
    "-q", "/candidate/tests/operations/test_module_boundary_synthetic.py::test_synthetic_product_journey",
    "--junitxml=/tmp/product.xml", "-o", "cache_dir=/tmp/pytest-cache", "--basetemp=/tmp/product-tests"])
verify()
if code:
    raise ValueError()
report = pathlib.Path("/tmp/product.xml").read_bytes()
cases = list(ET.fromstring(report).iter("testcase"))
if (len(cases) != 1 or cases[0].get("name") != "test_synthetic_product_journey"
    or any(cases[0].find(tag) is not None for tag in ("failure", "error", "skipped"))):
    raise ValueError()
result = json.loads(pathlib.Path("/tmp/module-boundary-product.json").read_bytes())
print("YGG_MODULE_PRODUCT=" + json.dumps({"result": result, "junit_sha256": hashlib.sha256(report).hexdigest()},
                                         sort_keys=True))
"""


def run_synthetic(snapshot: Path, root: Path, identity: dict[str, Any], run: str, channel: str) -> dict[str, Any]:
    """Run the actual Product test in a fresh container under the native host lease."""
    revision, tree, image = identity["source_sha"], identity["resource_tree"], identity["api_image_id"]
    acceptance.require_local_candidate(snapshot, revision, tree)
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None:
        raise OperationsAcceptanceRefusal("isolated_image_unqualified")
    image_info = json.loads(command(["docker", "image", "inspect", "--format",
        '{"id":{{json .Id}},"revision":{{json (index .Config.Labels "org.opencontainers.image.revision")}},'
        '"digests":{{json .RepoDigests}},"volumes":{{json (index .Config "Volumes")}}}', image]))
    if (image_info.get("id") != image or image_info.get("revision") != revision or image_info.get("volumes")
        or not any(ref.endswith("@" + identity["image_digest"]) for ref in image_info.get("digests") or [])):
        raise OperationsAcceptanceRefusal("isolated_image_unqualified")
    started = time()
    name = "ygg-module-product-" + uuid4().hex
    with tempfile.TemporaryDirectory(prefix="module-product-") as directory:
        source = Path(directory) / "candidate"
        source.mkdir(mode=0o755)
        if acceptance.materialize_candidate(snapshot, revision, source) != tree:
            raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
        identifier = command(["docker", "create", "--pull=never", "--interactive", "--name", name,
            "--label", "io.yggdrasil.module-boundary=" + name, "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--no-healthcheck",
            "--log-driver", "none", "--memory", "2g", "--pids-limit", "256",
            "--user", f"{os.geteuid()}:{os.getegid()}", "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
            "--mount", f"type=bind,src={source},dst=/candidate,readonly", "--entrypoint", "/usr/bin/env",
            image, "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp",
            "PYTHONPATH=/candidate", "PYTHONSAFEPATH=1", "PYTHONDONTWRITEBYTECODE=1",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "STORE_BACKEND=memory", "PKM_ENVIRONMENT=" + channel,
            "LLM_PROVIDER=mock", "python", "-I", "-B", "-c", SYNTHETIC_PROGRAM]).strip()
        if re.fullmatch(r"[0-9a-f]{64}", identifier) is None:
            raise OperationsAcceptanceRefusal("host_synthetic_uncertain")
        acceptance.isolated_container_state(identifier, name, image, source, ownership_only=True)
        try:
            acceptance.isolated_container_state(identifier, name, image, source)
            manifest = {key: identity[key] for key in ("resource_hashes", "producer_hashes")}
            manifest.update(channel=channel, run=synthetic_run(run, channel))
            argv = [sys.executable, str(snapshot / "scripts/run_with_host_lease.py"), "--resource", "pytest-not-pg",
                    "--execution-id", "module-product-" + revision[:12], "--wait-seconds", "120", "--",
                    "docker", "start", "--attach", "--interactive", identifier]
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                result = subprocess.run(argv, cwd=root, env=env, input=json.dumps(manifest),
                                        capture_output=True, text=True, timeout=720, check=False)
            except (OSError, subprocess.TimeoutExpired):
                raise OperationsAcceptanceRefusal("host_synthetic_uncertain") from None
            row = acceptance.isolated_container_state(identifier, name, image, source)
            lines = [line.removeprefix("YGG_MODULE_PRODUCT=") for line in result.stdout.splitlines()
                     if line.startswith("YGG_MODULE_PRODUCT=")]
            if result.returncode or row["state"] != "exited" or row["exit"] != 0 or len(lines) != 1:
                raise OperationsAcceptanceRefusal("host_synthetic_failed")
            try:
                evidence = json.loads(lines[0])
                if set(evidence) != {"result", "junit_sha256"}:
                    raise ValueError()
            except (ValueError, TypeError):
                raise OperationsAcceptanceRefusal("host_synthetic_unqualified") from None
        finally:
            acceptance.isolated_container_state(identifier, name, image, source, ownership_only=True)
            command(["docker", "rm", "--force", identifier])
    acceptance.require_local_candidate(snapshot, revision, tree)
    proof = {"status": "SYNTHETIC_PASS", "source_sha": revision, "resource_tree": tree, "image_id": image,
             "isolation": "network-none-readonly-tmpfs", "started_at": started, "finished_at": time(), **evidence}
    require_synthetic(proof, identity, run, channel)
    return proof


def host_endpoint(channel: str, operation: str, run: str, revision: str, stage: str, binding: str,
                  root: Path, snapshot: Path) -> None:
    """Fixed remote entrypoint; qualify before and after each bounded effect."""
    from tests.operations.module_boundary_host_transport import HOST_FAILURES

    try:
        arguments(channel, operation, run, revision, stage, binding)
        identity, pg, launch = qualify_host(channel, operation, revision, root, snapshot)
        qualified = host_binding(identity, pg, launch)
        if ((stage == "observe" and binding != qualified)
            or (stage in ("isolate", "synthetic") and
                binding[(0 if channel == "test" else 64):(64 if channel == "test" else 128)] != qualified)):
            raise OperationsAcceptanceRefusal("host_qualification_changed")
        proof = None
        if stage == "observe":
            proof = {"kind": "running_services", "identity_sha256": digest(identity),
                     "launch_sha256": digest(launch)}
        elif stage == "isolate":
            proof = acceptance.run_isolated(snapshot, identity, lease_root=root)
            acceptance.require_isolated_evidence(proof, identity)
        elif stage == "synthetic":
            proof = run_synthetic(snapshot, root, identity, run, channel)
        after = qualify_host(channel, operation, revision, root, snapshot)
        if after != (identity, pg, launch):
            raise OperationsAcceptanceRefusal("host_qualification_changed")
        print(json.dumps({"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
            "revision": revision, "stage": stage, "binding": binding, "status": "qualified",
            "identity": identity, "pg": pg, "launch": launch, "proof": proof}, sort_keys=True))
    except OperationsAcceptanceRefusal as exc:
        reason = exc.reason if exc.reason in HOST_FAILURES else "host_native_unqualified"
        print(json.dumps({"status": "BLOCKED", "reason": reason}))
    except Exception:
        print(json.dumps({"status": "BLOCKED", "reason": "host_native_unqualified"}))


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
