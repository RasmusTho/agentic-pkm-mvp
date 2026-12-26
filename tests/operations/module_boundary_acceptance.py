"""Candidate-bound Builder evidence for the module boundary journeys.

Native observations are read-only and use the existing single-binding profile.
The separate isolated Product journey runs against the exact Git tree. Its
results never stand in for an unobserved deployed failure or effect.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import math
import json
import os
import re
import stat
import tarfile
from pathlib import Path
import subprocess
import sys
import tempfile
from time import time
from typing import Any
from urllib.parse import quote
import xml.etree.ElementTree as ET

import httpx

from app.ops.native_operations_acceptance_runner import BAKED, NativeChannel, PRODUCERS, command
from app.ops.operations_acceptance import (
    OperationsAcceptanceRefusal, digest, require_identity, write_private,
)
from app.ops.pg_acceptance import require_pass

CANDIDATE_FIELDS = (
    "source_sha", "image_digest", "resource_tree", "resource_hashes",
    "producer_hashes", "sidecar", "execution_kind",
)
PROCESS_FIELDS = ("api_container_id", "ui_container_id", "api_image_id", "ui_image_id",
                  "operation_id", "native_receipt_sha256", "restart_operation_id")
SCENARIOS = (
    "scoped_visibility_and_freshness", "rebind_or_drain_failure",
    "retained_metadata_and_receipts", "host_refusal_before_archive",
    "disabled_builder_tooling",
)
SELECTOR = "tests/operations/test_module_boundary_acceptance.py"
ISOLATED_CASES = (
    "test_candidate_and_effect_qualification",
    "test_scoped_runtime_journeys[scoped_visibility_and_freshness]",
    "test_scoped_runtime_journeys[rebind_or_drain_failure]",
    "test_scoped_runtime_journeys[retained_metadata_and_receipts]",
    "test_scoped_runtime_journeys[host_refusal_before_archive]",
    "test_scoped_runtime_journeys[disabled_builder_tooling]",
    "test_same_candidate_receipt_completeness",
)
PRIVATE_ROOT = (Path.home() / "Library/Application Support/AgenticPKM/operations-acceptance-results"
                if sys.platform == "darwin" else
                Path("/var/lib/yggdrasil/bws-deploy/operations-acceptance-results"))


def require_same_candidate(identity: dict[str, Any], current: dict[str, Any], channel: str) -> None:
    require_identity(identity, channel=channel)
    require_identity(current, channel=channel)
    if (identity["execution_kind"] != "deployed" or current["execution_kind"] != "deployed"
        or any(identity.get(key) != current.get(key) for key in (*CANDIDATE_FIELDS, *PROCESS_FIELDS))):
        raise OperationsAcceptanceRefusal("running_candidate_or_process_mismatch")


def require_channel_pair(test: dict[str, Any], dev: dict[str, Any]) -> None:
    require_identity(test, channel="test")
    require_identity(dev, channel="dev")
    if (test["execution_kind"] != "deployed" or dev["execution_kind"] != "deployed"
        or test.get("api_image_id") != dev.get("api_image_id")
        or any(test.get(key) != dev.get(key) for key in CANDIDATE_FIELDS)):
        raise OperationsAcceptanceRefusal("same_candidate_dev_required")


def git_bytes(root: Path, *args: str) -> bytes:
    environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        return subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
            "-C", str(root), *args], env=environment, capture_output=True, check=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError):
        raise OperationsAcceptanceRefusal("isolated_candidate_unqualified") from None


def git_read(root: Path, *args: str) -> str:
    return git_bytes(root, *args).decode().strip()


def require_local_candidate(root: Path, revision: str, tree: str | None = None) -> str:
    if (git_read(root, "rev-parse", "HEAD") != revision
        or git_read(root, "status", "--porcelain", "--untracked-files=normal")
        or (tree is not None and git_read(root, "rev-parse", "HEAD^{tree}") != tree)):
        raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
    entrypoint = "tests/operations/module_boundary_acceptance.py"
    if git_read(root, "hash-object", "--no-filters", entrypoint) != git_read(root, "rev-parse", "HEAD:" + entrypoint):
        raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
    return git_read(root, "rev-parse", "HEAD^{tree}")


def parse_isolated_report(path: Path) -> dict[str, Any]:
    """Require every exact synthetic case once, with no skip or failure."""
    try:
        data = path.read_bytes()
        if len(data) > 1024 * 1024:
            raise ValueError()
        root = ET.fromstring(data)
        cases = list(root.iter("testcase"))
        names = [case.attrib["name"] for case in cases]
        if (len(names) != len(ISOLATED_CASES) or set(names) != set(ISOLATED_CASES)
            or any(case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped"))):
            raise ValueError()
        timings = {case.attrib["name"]: float(case.attrib["time"]) for case in cases}
        if any(not math.isfinite(seconds) or seconds < 0 for seconds in timings.values()):
            raise ValueError()
        return {"cases": {name: {"status": "passed", "seconds": seconds} for name, seconds in timings.items()},
                "junit_sha256": hashlib.sha256(data).hexdigest()}
    except (OSError, ET.ParseError, KeyError, TypeError, ValueError):
        raise OperationsAcceptanceRefusal("isolated_inventory_incomplete") from None


def materialize_candidate(root: Path, revision: str, destination: Path) -> str:
    """Materialize immutable Git blobs, checking every archived byte."""
    tree = require_local_candidate(root, revision)
    paths = ("tests", "scripts", "conftest.py", "pytest.ini", "pyproject.toml",
             "docker-compose.scalar-rollback.yml", "ops/scalar-rollback/nginx.conf",
             "docs/EPISODE_RESOLUTION_ENGINE/stream_registry.md", *BAKED, *PRODUCERS)
    records = git_bytes(root, "ls-tree", "-rz", revision, "--", *paths).decode()
    objects = {}
    for record in filter(None, records.split("\0")):
        header, name = record.split("\t", 1)
        mode, kind, oid = header.split()
        if mode not in {"100644", "100755"} or kind != "blob":
            raise OperationsAcceptanceRefusal("isolated_tree_unqualified")
        objects[name] = (mode, oid)
    try:
        archive = git_bytes(root, "archive", "--format=tar", revision, "--", *paths)
        seen = set()
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            for member in stream:
                name = member.name.rstrip("/")
                if member.isdir():
                    continue
                if not member.isfile() or name not in objects or name in seen:
                    raise ValueError()
                mode, oid = objects[name]
                data = stream.extractfile(member).read()
                if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != oid:
                    raise ValueError()
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o755 if mode == "100755" else 0o644)
                seen.add(name)
        if seen != set(objects):
            raise ValueError()
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError, AttributeError):
        raise OperationsAcceptanceRefusal("isolated_tree_unqualified") from None
    require_local_candidate(root, revision, tree)
    return tree


# This code runs inside the qualified image with no network, credentials or
# writable host mounts. Both the baked resources and the Git snapshot must
# match before and after the real Product contracts execute.
ISOLATED_PROGRAM = r"""
import hashlib, json, os, pathlib, sys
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
os.chdir("/tmp")
sys.path[:0] = ["/candidate", "/app"]
import app
if not pathlib.Path(app.__file__).is_relative_to("/candidate"):
    raise ValueError()
from tests.operations.module_boundary_acceptance import parse_isolated_report, SELECTOR, ISOLATED_CASES
import pytest
code = pytest.main(["-p", "pytest_asyncio.plugin", "-p", "anyio.pytest_plugin",
    "--import-mode=importlib", "-q", *["/candidate/" + SELECTOR + "::" + name for name in ISOLATED_CASES],
    "--junitxml=/tmp/boundary.xml",
    "-o", "cache_dir=/tmp/pytest-cache", "--basetemp=/tmp/boundary-tests"])
verify()
if code:
    raise ValueError()
result = parse_isolated_report(pathlib.Path("/tmp/boundary.xml"))
print("YGG_MODULE_BOUNDARY=" + json.dumps(result, sort_keys=True))
"""


def isolated_container_state(identifier: str, name: str, image: str, source: Path,
                             *, ownership_only: bool = False) -> dict[str, Any]:
    # Inspect only isolation metadata. Container environment and credentials are
    # never requested or printed.
    template = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
        '"network":{{json .HostConfig.NetworkMode}},"readonly":{{json .HostConfig.ReadonlyRootfs}},'
        '"capdrop":{{json .HostConfig.CapDrop}},"privileged":{{json .HostConfig.Privileged}},'
        '"security":{{json .HostConfig.SecurityOpt}},"tmpfs":{{json .HostConfig.Tmpfs}},'
        '"ports":{{json .HostConfig.PortBindings}},"mounts":{{json .Mounts}},'
        '"owner":{{json (index .Config.Labels "io.yggdrasil.module-boundary")}},'
        '"state":{{json .State.Status}},"exit":{{json .State.ExitCode}}}')
    try:
        row = json.loads(command(["docker", "inspect", "--type", "container", "--format", template, identifier]))
        if row["id"] != identifier or row["name"] != "/" + name or row["owner"] != name:
            raise ValueError()
        if ownership_only:
            return row
        mounts = row["mounts"]
        binds = [mount for mount in mounts if mount["Type"] == "bind"]
        if (row["image"] != image or row["network"] != "none" or row["readonly"] is not True
            or row["capdrop"] != ["ALL"] or row["privileged"] or row["ports"]
            or not any(value in {"no-new-privileges", "no-new-privileges:true"} for value in row["security"] or [])
            or set(row["tmpfs"] or {}) != {"/tmp"}
            or len(binds) != 1 or binds[0]["Source"] != str(source) or binds[0]["Destination"] != "/candidate"
            or binds[0]["RW"] is not False or any(m["Type"] not in {"bind", "tmpfs"} for m in mounts)):
            raise ValueError()
        return row
    except (KeyError, TypeError, ValueError):
        raise OperationsAcceptanceRefusal("isolated_container_unqualified") from None


def run_isolated(root: Path, identity: dict[str, Any], *, lease_root: Path | None = None) -> dict[str, Any]:
    """Run the exact image and Git snapshot in a networkless disposable container."""
    from uuid import uuid4
    revision, tree, image = identity["source_sha"], identity["resource_tree"], identity["api_image_id"]
    require_local_candidate(root, revision, tree)
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None:
        raise OperationsAcceptanceRefusal("isolated_image_unqualified")
    image_info = json.loads(command(["docker", "image", "inspect", "--format",
        '{"id":{{json .Id}},"revision":{{json (index .Config.Labels "org.opencontainers.image.revision")}},'
        '"digests":{{json .RepoDigests}},"volumes":{{json (index .Config "Volumes")}}}', image]))
    if (image_info.get("id") != image or image_info.get("revision") != revision or image_info.get("volumes")
        or not any(ref.endswith("@" + identity["image_digest"]) for ref in image_info.get("digests") or [])):
        raise OperationsAcceptanceRefusal("isolated_image_unqualified")
    started = time()
    name = "ygg-module-boundary-" + uuid4().hex
    with tempfile.TemporaryDirectory(prefix="module-boundary-") as directory:
        source = Path(directory) / "candidate"
        source.mkdir(mode=0o755)
        if materialize_candidate(root, revision, source) != tree:
            raise OperationsAcceptanceRefusal("isolated_tree_unqualified")
        identifier = command(["docker", "create", "--pull=never", "--interactive", "--name", name,
            "--label", "io.yggdrasil.module-boundary=" + name, "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--no-healthcheck",
            "--log-driver", "none", "--memory", "2g", "--pids-limit", "256",
            "--user", f"{os.geteuid()}:{os.getegid()}", "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
            "--mount", f"type=bind,src={source},dst=/candidate,readonly", "--entrypoint", "/usr/bin/env",
            image, "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp",
            "PYTHONPATH=/candidate", "PYTHONSAFEPATH=1", "PYTHONDONTWRITEBYTECODE=1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "STORE_BACKEND=memory", "PKM_ENVIRONMENT=test", "LLM_PROVIDER=mock",
            "python", "-I", "-B", "-c", ISOLATED_PROGRAM]).strip()
        if re.fullmatch(r"[0-9a-f]{64}", identifier) is None:
            raise OperationsAcceptanceRefusal("isolated_container_creation_uncertain")
        # Never remove a container whose exact ownership and isolation cannot
        # be read back. An uncertain start is never retried.
        isolated_container_state(identifier, name, image, source, ownership_only=True)
        try:
            isolated_container_state(identifier, name, image, source)
            manifest = {key: identity[key] for key in ("resource_hashes", "producer_hashes")}
            argv = [sys.executable, str(root / "scripts/run_with_host_lease.py"), "--resource", "pytest-not-pg",
                "--execution-id", "module-boundary-" + revision[:12], "--wait-seconds", "120", "--",
                "docker", "start", "--attach", "--interactive", identifier]
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                # The native checkout owns the shared repo-common lease. The
                # private snapshot has a separate Git common directory.
                result = subprocess.run(argv, cwd=lease_root or root, env=env, input=json.dumps(manifest),
                    capture_output=True, text=True, timeout=720, check=False)
            except (OSError, subprocess.TimeoutExpired):
                raise OperationsAcceptanceRefusal("isolated_execution_uncertain") from None
            row = isolated_container_state(identifier, name, image, source)
            lines = [line.removeprefix("YGG_MODULE_BOUNDARY=") for line in result.stdout.splitlines()
                     if line.startswith("YGG_MODULE_BOUNDARY=")]
            if result.returncode or row["state"] != "exited" or row["exit"] != 0 or len(lines) != 1:
                raise OperationsAcceptanceRefusal("isolated_execution_failed")
            try:
                proof = json.loads(lines[0])
                if set(proof["cases"]) != set(ISOLATED_CASES) or not re.fullmatch(r"[0-9a-f]{64}", proof["junit_sha256"]):
                    raise ValueError()
                if any(case.get("status") != "passed" for case in proof["cases"].values()):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise OperationsAcceptanceRefusal("isolated_inventory_incomplete") from None
        finally:
            isolated_container_state(identifier, name, image, source, ownership_only=True)
            command(["docker", "rm", "--force", identifier])
    require_local_candidate(root, revision, tree)
    return {"status": "ISOLATED_PASS", "source_sha": revision, "resource_tree": tree,
            "image_id": image, "isolation": "network-none-readonly-tmpfs", "started_at": started,
            "finished_at": time(), **proof}


def require_isolated_evidence(proof: dict[str, Any], identity: dict[str, Any]) -> None:
    try:
        if (proof["status"] != "ISOLATED_PASS" or proof["source_sha"] != identity["source_sha"]
            or proof["resource_tree"] != identity["resource_tree"] or proof["image_id"] != identity["api_image_id"]
            or proof["isolation"] != "network-none-readonly-tmpfs"
            or set(proof["cases"]) != set(ISOLATED_CASES)
            or any(case.get("status") != "passed" for case in proof["cases"].values())
            or re.fullmatch(r"[0-9a-f]{64}", proof["junit_sha256"]) is None
            or not proof["started_at"] <= proof["finished_at"]):
            raise ValueError()
    except (KeyError, TypeError, AttributeError, ValueError):
        raise OperationsAcceptanceRefusal("isolated_inventory_incomplete") from None


def qualify_observation(observed: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    """Consume only the existing current native fixture and its original receipt."""
    try:
        binding = observed["binding"]
        require_same_candidate(binding["identity"], identity, identity["channel"])
        if binding["identity"] != identity or not all(binding.get(key) for key in
            ("binding_id", "principal_id", "instance_identity", "selection", "slots")):
            raise ValueError()
        for probe in ("native_doctor", "native_invariants", "source_store_index_links"):
            if observed[probe].get("checked") is not True or observed[probe].get("status") != "healthy":
                raise ValueError()
        for role in ("read", "edit"):
            source = observed["sources"][role]
            original = binding["source_inventory"][role]
            if (source["artifact_id"] != original["artifact_id"] or source["path"] != original["path"]
                or not source.get("source_sha256") or not all(source.get(key) is True for key in (
                    "source_store_match", "store_index_match", "store_locator_match",
                    "index_locator_match", "link_read_checked"))):
                raise ValueError()
        if (observed["sources"]["read"]["source_sha256"] != binding["source_inventory"]["read"]["seed_sha256"]
            or observed["sources"]["edit"]["source_sha256"] == binding["source_inventory"]["edit"]["seed_sha256"]):
            raise ValueError()
        slot = "edit" if identity["channel"] == "test" else "dev-smoke"
        reference = "acceptance:" + identity["operation_id"] + ":" + slot
        original_receipt = observed["receipts"][reference]
        intent = next(row["intent"] for row in binding["slots"] if row["id"] == slot)
        selection = binding["selection"]
        target = binding["source_inventory"]["edit"]["artifact_id"]
        if (selection["principal_id"] != binding["principal_id"]
            or selection["instance_identity"] != binding["instance_identity"]
            or selection["vault_binding_ids"] != [binding["binding_id"]]
            or intent["operation_id"] != "artifact.update" or intent["targets"] != [{"artifact_id": target}]
            or original_receipt.get("request_id") != reference
            or original_receipt.get("operation_id") != "artifact.update"
            or (original_receipt.get("receipt") or {}).get("status") != "committed"
            or (original_receipt.get("convergence") or {}).get("source_effect") != "committed"
            or len(original_receipt.get("items") or []) != 1
            or original_receipt["items"][0].get("resource_id") != target
            or original_receipt["items"][0].get("resulting_version") != observed["sources"]["edit"]["source_sha256"]
            or original_receipt.get("context", {}).get("active_context_ref") != selection["context_id"]
            or original_receipt.get("context", {}).get("vault_generation") != str(selection["generation"])
            or observed["native_invariants"]["receipt_hashes"].get(reference) != digest(original_receipt)
            or observed["source_store_index_links"]["sources"] != observed["sources"]):
            raise ValueError()
        return {"binding": binding, "sources": {role: observed["sources"][role] for role in ("read", "edit")},
                "original_receipt": original_receipt}
    except (KeyError, TypeError, AttributeError, ValueError, StopIteration):
        raise OperationsAcceptanceRefusal("current_native_synthetic_binding_unqualified") from None


def scoped_sources(client: Any, proof: dict[str, Any], run_id: str | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    """Observe only the native-qualified synthetic source and receipt."""
    binding = proof["binding"]
    issued = client.post("/api/companion/active-context/selection", json={"vault_binding_ids": [binding["binding_id"]]})
    if issued.status_code != 201:
        raise OperationsAcceptanceRefusal("native_selection_refused")
    selected = issued.json()
    context = selected["context"]
    if (context.get("principal_id") != binding["principal_id"]
        or context.get("instance_identity") != binding["instance_identity"]
        or context.get("vault_binding_ids") != [binding["binding_id"]]):
        raise OperationsAcceptanceRefusal("native_selection_scope_mismatch")
    headers = {"X-Active-Context-Session": selected["context_selection_id"]}
    sources = {}
    for role, expected in proof["sources"].items():
        command = {"operation_id": "artifact.read",
            "request_id": "module-boundary-read:" + (run_id + ":" if run_id else "") + binding["identity"]["operation_id"] + ":" + role,
            "active_context_ref": context["context_id"], "vault_generation": str(context["generation"]),
            "target_binding_id": binding["binding_id"], "arguments": {},
            "targets": [{"artifact_id": expected["artifact_id"]}]}
        response = client.post("/api/operations", json=command, headers=headers)
        if response.status_code != 200:
            raise OperationsAcceptanceRefusal("scoped_read_refused")
        outcome = response.json()
        items = outcome.get("items", [])
        if outcome.get("status") != "succeeded" or len(items) != 1:
            raise OperationsAcceptanceRefusal("scoped_read_unavailable")
        payload = items[0].get("payload", {})
        scope, freshness, body = payload.get("vault_context", {}), payload.get("freshness", {}), payload.get("body")
        if (items[0].get("resource_id") != expected["artifact_id"]
            or payload.get("current_locator") != expected["path"]
            or scope.get("vault_binding_id") != binding["binding_id"]
            or scope.get("context_id") != context["context_id"]
            or scope.get("context_generation") != context["generation"]
            or freshness.get("state") != "source_read" or freshness.get("context_generation") != context["generation"]
            or not isinstance(body, str) or hashlib.sha256(body.encode()).hexdigest() != expected["source_sha256"]):
            raise OperationsAcceptanceRefusal("scoped_source_or_freshness_mismatch")
        sources[role] = {"artifact_id": expected["artifact_id"], "source_sha256": expected["source_sha256"],
                         "context_generation": context["generation"]}
    return sources, headers


def scoped_read(client: Any, proof: dict[str, Any], run_id: str | None = None) -> dict[str, Any]:
    sources, headers = scoped_sources(client, proof, run_id) if run_id else scoped_sources(client, proof)
    binding = proof["binding"]
    original = proof["original_receipt"]
    reference = original.get("request_id")
    if not isinstance(reference, str) or not reference:
        raise OperationsAcceptanceRefusal("retained_receipt_reference_missing")
    response = client.get("/api/operations/receipts/" + quote(reference, safe=""), headers=headers)
    if response.status_code != 200 or response.json() != original:
        raise OperationsAcceptanceRefusal("retained_receipt_unavailable")
    return {"binding_id": binding["binding_id"], "principal_id": binding["principal_id"],
            "instance_identity": binding["instance_identity"], "sources": sources,
            "original_receipt_sha256": digest(original)}


def native_observation(native: NativeChannel, identity: dict[str, Any], client: Any,
                       run_id: str | None = None, observation_sha256: str | None = None) -> dict[str, Any]:
    native.identity = identity
    before = qualify_observation(native.observe(), identity)
    if observation_sha256 is not None and digest(before) != observation_sha256:
        raise OperationsAcceptanceRefusal("native_observation_changed")
    restart_before = dict(native.restart_binding) if native.restart_binding else None
    result = scoped_read(client, before, run_id) if run_id else scoped_read(client, before)
    after = qualify_observation(native.observe(), identity)
    if after != before:
        raise OperationsAcceptanceRefusal("native_observation_changed")
    _, latest = qualified_identity(native)
    require_same_candidate(identity, latest, identity["channel"])
    if native.restart_binding != restart_before:
        raise OperationsAcceptanceRefusal("native_process_changed_during_read")
    return result


def native_configuration(native: NativeChannel) -> Any:
    from app.ops.postgres_deploy_linux import LinuxConfig
    return LinuxConfig.load(native.channel, require_runtime_env=False)


def qualified_identity(native: NativeChannel) -> tuple[Path, dict[str, Any]]:
    """Read the original or its separately committed native restart successor.

    The retained owner verifies the original request, current successor,
    actual process replacement and unchanged candidate. Never call admit(),
    which may prepare a new native context.
    """
    config = native_configuration(native)
    current = config.journal.read()
    if current is None:
        raise OperationsAcceptanceRefusal("current_committed_full_native_operation_required")
    if current.operation_id == native.operation_id:
        if native.restart_binding:
            raise OperationsAcceptanceRefusal("retained_native_history_regressed")
        root, identity = native.candidate_identity()
        native.identity, native.repository = identity, root
        return root, identity
    previous = native.restart_binding
    try:
        binding = native._retained_admission(config)
    except Exception:
        native.restart_binding = previous
        raise
    if previous is not None and native.restart_binding != previous:
        native.restart_binding = previous
        raise OperationsAcceptanceRefusal("native_process_changed_during_read")
    identity = binding["identity"]
    require_identity(identity, channel=native.channel)
    if identity["operation_id"] != native.operation_id or not native.restart_binding:
        raise OperationsAcceptanceRefusal("foreign_or_changed_retained_native_context")
    return config.root, identity


def existing_pg_evidence(native: NativeChannel, identity: dict[str, Any]) -> dict[str, Any]:
    if native.restart_binding:
        # The current journal belongs to the verified restart. Read the
        # original operation through the existing historical owner.
        receipt, _ = native._native_record(native_configuration(native), identity["operation_id"], historical=True)
    else:
        _, receipt, _ = native._native()
    if digest(receipt) != identity["native_receipt_sha256"]:
        raise OperationsAcceptanceRefusal("native_original_receipt_changed")
    pg = receipt.get("pg_acceptance")
    require_pass(pg, identity["source_sha"], identity["image_digest"], identity["channel"], identity["operation_id"])
    if pg["resource_tree"] != identity["resource_tree"] or pg["app_image_id"] != identity["api_image_id"]:
        raise OperationsAcceptanceRefusal("native_pg_candidate_mismatch")
    return {key: pg[key] for key in ("source_sha", "image_digest", "resource_tree", "app_image_id",
                                      "selected", "passed", "report_hash")}


def run(test_operation: str, dev_operation: str, root: Path) -> dict[str, Any]:
    started = time()
    channels = {channel: NativeChannel(channel, operation) for channel, operation in
                (("test", test_operation), ("dev", dev_operation))}
    identities = {channel: qualified_identity(native)[1] for channel, native in channels.items()}
    require_channel_pair(identities["test"], identities["dev"])
    pg = {channel: existing_pg_evidence(native, identities[channel]) for channel, native in channels.items()}
    # Both original contexts must qualify before any isolated synthetic effect.
    for channel, native in channels.items():
        _, current = qualified_identity(native)
        require_same_candidate(identities[channel], current, channel)
        qualify_observation(native_probe(native, identities[channel]), identities[channel])
    isolated = run_isolated(root, identities["test"])
    require_isolated_evidence(isolated, identities["test"])
    live = {}
    for channel, port in (("test", 18002), ("dev", 18001)):
        native, identity = channels[channel], identities[channel]
        try:
            # Probe the existing native context before even opening a Product client.
            qualify_observation({**native_probe(native, identity)}, identity)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False,
                              follow_redirects=False) as client:
                live[channel] = {"status": "observed", "proof": native_observation(native, identity, client)}
        except (OperationsAcceptanceRefusal, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            live[channel] = {"status": "blocked", "reason": exc.reason if isinstance(exc, OperationsAcceptanceRefusal)
                             else "qualified_live_observation_unavailable"}
    # Isolated journeys never attest the channel. Both direct channel
    # observations and the separately bound isolated inventory are required.
    accepted = all(item["status"] == "observed" for item in live.values())
    return {"schema": "module-boundary-acceptance.v1", "status": "PASS" if accepted else "BLOCKED",
        "acceptance_basis": "qualified_live_observations_and_same_candidate_isolated_contracts",
        "identities": identities, "existing_native_pg": pg, "isolated": isolated, "live": live,
        "native_restart_bindings": {channel: native.restart_binding for channel, native in channels.items()},
        "scenario_evidence": {
            "scoped_visibility_and_freshness": ["live:test", "isolated:two_scopes"],
            "rebind_or_drain_failure": ["isolated:rebind_or_drain_failure"],
            "retained_metadata_and_receipts": ["live:test", "isolated:retained_metadata_and_receipts"],
            "host_refusal_before_archive": ["isolated:host_refusal_before_archive"],
            "disabled_builder_tooling": ["isolated:disabled_builder_tooling"],
            "dev_smoke": ["live:dev"],
        },
        "deployed_unproven": ["second_binding", "rebind_or_drain_failure",
                              "host_refusal_before_archive", "disabled_builder_tooling"],
        "started_at": started, "finished_at": time(), "source_replays": 0}


def native_probe(native: NativeChannel, identity: dict[str, Any]) -> dict[str, Any]:
    native.identity = identity
    return native.observe()


def require_private_destination(path: Path) -> None:
    try:
        if (not path.is_absolute() or ".." in path.parts or not path.is_relative_to(PRIVATE_ROOT)
            or any(parent.is_symlink() for parent in path.parents) or os.path.lexists(path)):
            raise ValueError()
        info = path.parent.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or not stat.S_ISDIR(info.st_mode):
            raise ValueError()
    except (OSError, ValueError):
        raise OperationsAcceptanceRefusal("private_output_required") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-operation", required=True)
    parser.add_argument("--dev-operation", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--transport", choices=("local", "split"), default="local")
    parser.add_argument("--resume", action="store_true", help="resume a completed split boundary")
    args = parser.parse_args()
    try:
        require_private_destination(args.output)
        root = Path(__file__).resolve().parents[2]
        if args.transport == "split":
            from tests.operations.module_boundary_split import run_split
            result = run_split(args.test_operation, args.dev_operation, root, args.output, resume=args.resume)
        else:
            if args.resume:
                raise OperationsAcceptanceRefusal("split_transport_required")
            result = run(args.test_operation, args.dev_operation, root)
            write_private(args.output, result, create=True)
        print(json.dumps({"status": result["status"], "receipt_sha256": digest(result)}))
        return 0 if result["status"] == "PASS" else 1
    except Exception as exc:
        reason = exc.reason if isinstance(exc, OperationsAcceptanceRefusal) else "native_prerequisite_unavailable"
        print(json.dumps({"status": "BLOCKED", "reason": reason}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
