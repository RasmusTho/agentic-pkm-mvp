"""Fixed operator reader, pinned by the SSH bootstrap.

This file is transmitted from the operator's reviewed Git checkout. It runs
against the installed native reader on the guest; guest candidate Python is
never imported or executed by the host. Candidate code runs only in the
restricted disposable container below.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import resource
import stat
import subprocess
import sys
import tarfile
import tempfile
from time import time
from uuid import UUID, uuid4, uuid5

from app.ops.native_operations_acceptance_runner import (
    BAKED, BROWSER_PROBE, PACKAGE_PROBE, PRODUCERS, SDK_PYTHON, NativeChannel, command,
)
from app.ops.operations_acceptance import OperationsAcceptanceRefusal, digest
from app.ops.pg_acceptance import require_pass

SCHEMA = "module-boundary-host-observation.v1"
PINNED_ROOT = "a73d399a334308ddd99cfbe111c70af6be5ba9a7"
LAUNCH = {
    "Dockerfile": (PINNED_ROOT, "d204ad2c24c47c2b5378f6a17345384ad6d4fa05"),
    "docker-compose.yaml": ("03a8ce561753633544608170732ba37e6fa5f1b7",
                            "a5a1bb40a88430c00f05b633d5cfca29db8bdb7b"),
}
CASES = (
    "test_candidate_and_effect_qualification",
    "test_scoped_runtime_journeys[scoped_visibility_and_freshness]",
    "test_scoped_runtime_journeys[rebind_or_drain_failure]",
    "test_scoped_runtime_journeys[retained_metadata_and_receipts]",
    "test_scoped_runtime_journeys[host_refusal_before_archive]",
    "test_scoped_runtime_journeys[disabled_builder_tooling]",
    "test_same_candidate_receipt_completeness",
)
LEASE_SCRIPT = "scripts/run_with_host_lease.py"
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
       "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


MAX_GIT_FILES = 12000
MAX_GIT_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_BYTES = 160 * 1024 * 1024


def git_command(root, *args):
    return ["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null", "-C", str(root), *args]


def git_to_file(root, args, output, limit, data=None):
    def limit_output():
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        cap = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))

    subprocess.run(git_command(root, *args), input=data, stdout=output, stderr=subprocess.DEVNULL,
                   env=ENV, check=True, timeout=300, preexec_fn=limit_output)
    output.seek(0)


def git(root, *args):
    with tempfile.TemporaryFile() as output:
        git_to_file(root, args, output, 16 * 1024 * 1024)
        return output.read()


def git_text(root, *args):
    return git(root, *args).decode().strip()


def git_blob_hashes(root, objects):
    """Hash exact Git blobs in one bounded batch without invoking guest code."""
    ids = list(dict.fromkeys(objects))
    if len(ids) > MAX_GIT_FILES or any(re.fullmatch(r"[0-9a-f]{40}", oid) is None for oid in ids):
        raise OperationsAcceptanceRefusal("host_producer_unqualified")
    data = "".join(oid + "\n" for oid in ids).encode()
    sizes = subprocess.run(git_command(root, "cat-file", "--batch-check"), input=data,
        env=ENV, capture_output=True, check=True, timeout=300).stdout.decode().splitlines()
    total = 0
    expected_sizes = {}
    for oid, line in zip(ids, sizes, strict=True):
        parts = line.split()
        if len(parts) != 3 or parts[:2] != [oid, "blob"] or not parts[2].isdigit():
            raise OperationsAcceptanceRefusal("host_producer_unqualified")
        size = int(parts[2])
        expected_sizes[oid] = size
        total += size
        if size > 16 * 1024 * 1024 or total > MAX_GIT_BYTES:
            raise OperationsAcceptanceRefusal("host_producer_unqualified")
    hashes = {}
    # Git computes its own object IDs using its collision detection. SHA256
    # binds the resulting exact bytes to the installed and archived files.
    with tempfile.TemporaryDirectory(prefix="module-boundary-git-") as directory, tempfile.TemporaryFile() as stream:
        git_to_file(root, ("cat-file", "--batch"), stream, MAX_GIT_BYTES + MAX_GIT_FILES * 128, data)
        for index, oid in enumerate(ids):
            header = stream.readline().decode().strip().split()
            if len(header) != 3 or header[:2] != [oid, "blob"] or header[2] != str(expected_sizes[oid]):
                raise OperationsAcceptanceRefusal("host_producer_unqualified")
            size = int(header[2])
            content = stream.read(size)
            if len(content) != size or stream.read(1) != b"\n":
                raise OperationsAcceptanceRefusal("host_producer_unqualified")
            hashes[oid] = hashlib.sha256(content).hexdigest()
            (Path(directory) / str(index)).write_bytes(content)
        if stream.read(1):
            raise OperationsAcceptanceRefusal("host_producer_unqualified")
        checked = subprocess.run(["git", "hash-object", "--no-filters", "--stdin-paths"],
            cwd=directory, input="".join(str(i) + "\n" for i in range(len(ids))).encode(),
            env=ENV, capture_output=True, check=True, timeout=300).stdout.decode().splitlines()
        if checked != ids:
            raise OperationsAcceptanceRefusal("host_producer_unqualified")
    return hashes


def trusted_bytes(root, name):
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


def installed_launch(root):
    try:
        if git_text(root, "rev-parse", "HEAD") != PINNED_ROOT:
            raise ValueError()
        result = {}
        for name, (commit, oid) in LAUNCH.items():
            if git_text(root, "rev-parse", commit + ":" + name) != oid:
                raise ValueError()
            data = trusted_bytes(root, name)
            if hashlib.sha256(data).hexdigest() != git_blob_hashes(root, [oid])[oid]:
                raise ValueError()
            result[name] = {"commit": commit, "blob": oid, "sha256": hashlib.sha256(data).hexdigest()}
        return result
    except (OSError, ValueError, subprocess.SubprocessError, OperationsAcceptanceRefusal):
        raise OperationsAcceptanceRefusal("host_launch_unqualified") from None


class HostChannel(NativeChannel):
    """Keep installed launch provenance separate from candidate resources."""
    def _git(self, root, *args):
        return git(root, *args).decode().strip()

    def _package(self, root, revision):
        # Preserve the native installed probes, but qualify every candidate
        # sidecar blob with the same bounded Git identity check as resources.
        package = json.loads(command([str(SDK_PYTHON), "-I", "-c", PACKAGE_PROBE]))
        records = git(root, "ls-tree", "-rz", revision, "--", "mimer-mcp-sidecar/mimer_mcp_sidecar")
        entries = []
        for record in filter(None, records.decode().split("\0")):
            header, name = record.split("\t", 1)
            mode, kind, oid = header.split()
            if mode not in ("100644", "100755") or kind != "blob":
                raise OperationsAcceptanceRefusal("sidecar_source_resource_unqualified")
            entries.append((name.removeprefix("mimer-mcp-sidecar/"), oid))
        hashes = git_blob_hashes(root, (oid for _, oid in entries))
        files = {name: hashes[oid] for name, oid in entries}
        if not files or package.get("distribution") != "mimer-mcp-sidecar" or package.get("files") != files:
            raise OperationsAcceptanceRefusal("installed_sidecar_differs_from_candidate")
        version = re.fullmatch(r"1\.([0-9]+)\.[0-9]+", str(package.get("sdk_version")))
        if version is None or int(version[1]) < 29:
            raise OperationsAcceptanceRefusal("official_sdk_version_outside_distribution_contract")
        package["browser"] = json.loads(command([str(SDK_PYTHON), "-I", "-c", BROWSER_PROBE]))
        package["source_sha"] = revision
        return package

    def _resources(self, root, revision):
        installed_launch(root)
        resources, producers = {}, {}
        records = git(root, "ls-tree", "-rz", revision, "--", *BAKED, *PRODUCERS).decode()
        entries = []
        for record in filter(None, records.split("\0")):
            header, name = record.split("\t", 1)
            mode, kind, oid = header.split()
            if mode not in ("100644", "100755") or kind != "blob":
                raise OperationsAcceptanceRefusal("host_producer_unqualified")
            entries.append((name, oid))
        hashes = git_blob_hashes(root, (oid for _, oid in entries))
        for name, oid in entries:
            measured = hashes[oid]
            if name in PRODUCERS:
                if name not in LAUNCH and hashlib.sha256(trusted_bytes(root, name)).hexdigest() != measured:
                    raise OperationsAcceptanceRefusal("host_producer_unqualified")
                producers[name] = measured
            if any(name == path or name.startswith(path + "/") for path in BAKED):
                resources[name] = measured
        if set(producers) != set(PRODUCERS) or not resources:
            raise OperationsAcceptanceRefusal("host_producer_unqualified")
        return resources, producers

    def _running(self, revision, image_digest):
        # The native reader's UI DNS probe normally starts Python in the
        # container's working directory. Isolate imports from all candidate
        # files and site hooks while preserving the same gateway checks.
        observed = {}
        for service in ("api", "companion-ui"):
            identifiers = command(["docker", "ps", "-q", "--no-trunc", "--filter",
                "label=com.docker.compose.project=pkm-" + self.channel, "--filter",
                "label=com.docker.compose.service=" + service]).split()
            if len(identifiers) != 1 or re.fullmatch(r"[0-9a-f]{64}", identifiers[0]) is None:
                raise OperationsAcceptanceRefusal("host_native_unqualified")
            rows = json.loads(command(["docker", "inspect", identifiers[0]]))
            if len(rows) != 1:
                raise OperationsAcceptanceRefusal("host_native_unqualified")
            row = rows[0]
            labels = row["Config"].get("Labels", {})
            images = json.loads(command(["docker", "image", "inspect", row["Image"]]))
            if (not row["State"]["Running"] or labels.get("org.opencontainers.image.revision") != revision
                or labels.get("com.docker.compose.project") != "pkm-" + self.channel
                or labels.get("com.docker.compose.service") != service or len(images) != 1
                or not any(ref.endswith("@" + image_digest) for ref in images[0].get("RepoDigests", []))):
                raise OperationsAcceptanceRefusal("host_native_unqualified")
            for mount in row.get("Mounts", []):
                destination = PurePosixPath(mount.get("Destination", "/"))
                if any(PurePosixPath("/app/" + name).is_relative_to(destination)
                       or destination.is_relative_to(PurePosixPath("/app/" + name)) for name in BAKED):
                    raise OperationsAcceptanceRefusal("host_native_unqualified")
            environment = dict(entry.split("=", 1) for entry in row["Config"].get("Env", []) if "=" in entry)
            if (row["Config"].get("Entrypoint") is not None or environment.get("PKM_ENVIRONMENT") != self.channel
                or environment.get("PKM_ACTIVATION_SCOPE", "full") != "full"
                or environment.get("VCS_REF") != revision):
                raise OperationsAcceptanceRefusal("host_native_unqualified")
            observed[service] = row
        from app.ops.native_channel_probe import validate_native_gateway
        api_port, ui_port = ((18001, 8111) if self.channel == "dev" else (18002, 8112))
        values = {"channel": self.channel, "expected_sha": revision,
                  "api_url": f"http://127.0.0.1:{api_port}", "ui_url": f"http://127.0.0.1:{ui_port}"}
        probe = ("import json,socket;print(json.dumps(sorted({x[4][0] for x in "
                 "socket.getaddrinfo('api',8000,type=socket.SOCK_STREAM)})))")
        resolved = json.loads(command(["docker", "exec", "--workdir", "/", observed["companion-ui"]["Id"],
            "/usr/local/bin/python", "-I", "-S", "-B", "-c", probe]))
        validate_native_gateway(values, observed["api"], observed["companion-ui"], resolved)
        return observed

    def _qualified_running(self, root, revision, image_digest, receipt):
        installed_launch(root)
        running = self._running(revision, image_digest)
        import yaml
        compose = yaml.safe_load(trusted_bytes(root, "docker-compose.yaml"))
        expected = [item.replace("$$", "$") for item in compose["services"]["api"]["command"]]
        if (running["api"]["Config"].get("Cmd") != expected
            or running["api"]["Config"].get("WorkingDir") != "/app"
            or running["companion-ui"]["Config"].get("WorkingDir") != "/app/companion-ui/companion-app"
            or running["api"]["Image"] != receipt["pg_acceptance"]["app_image_id"]):
            raise OperationsAcceptanceRefusal("host_native_unqualified")
        return running


def qualify_host(channel, operation, revision, root):
    launch = installed_launch(root)
    native = HostChannel(channel, operation)
    native_root, identity = native.candidate_identity()
    if native_root != root or identity["source_sha"] != revision or identity["execution_kind"] != "deployed":
        raise OperationsAcceptanceRefusal("host_native_unqualified")
    _, receipt, _ = native._native()
    if digest(receipt) != identity["native_receipt_sha256"]:
        raise OperationsAcceptanceRefusal("host_native_unqualified")
    pg = receipt["pg_acceptance"]
    require_pass(pg, revision, identity["image_digest"], channel, operation)
    if pg["resource_tree"] != identity["resource_tree"] or pg["app_image_id"] != identity["api_image_id"]:
        raise OperationsAcceptanceRefusal("host_native_unqualified")
    if installed_launch(root) != launch:
        raise OperationsAcceptanceRefusal("host_qualification_changed")
    return identity, {key: pg[key] for key in ("source_sha", "image_digest", "resource_tree",
            "app_image_id", "selected", "passed", "report_hash")}, launch


def host_binding(identity, pg, launch):
    return digest({"identity": identity, "pg": pg, "launch": launch})


def synthetic_run(run, channel):
    return str(uuid5(UUID(run), "module-boundary-synthetic:" + channel))


def materialize(root, revision, destination):
    """Copy verified Git blobs only; no Git metadata or host code execution."""
    paths = ("tests", "scripts", "conftest.py", "pytest.ini", "pyproject.toml",
             "docker-compose.scalar-rollback.yml", "ops/scalar-rollback/nginx.conf",
             "docs/EPISODE_RESOLUTION_ENGINE/stream_registry.md", *BAKED, *PRODUCERS)
    objects = {}
    for record in filter(None, git(root, "ls-tree", "-rz", revision, "--", *paths).decode().split("\0")):
        header, name = record.split("\t", 1)
        mode, kind, oid = header.split()
        path = Path(name)
        if (mode not in ("100644", "100755") or kind != "blob" or path.is_absolute()
            or ".." in path.parts or ".git" in path.parts):
            raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
        objects[name] = (mode, oid)
        if len(objects) > MAX_GIT_FILES:
            raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
    hashes = git_blob_hashes(root, (oid for _, oid in objects.values()))
    seen = set()
    with tempfile.TemporaryFile() as archive:
        git_to_file(root, ("archive", "--format=tar", revision, "--", *paths), archive, MAX_ARCHIVE_BYTES)
        with tarfile.open(fileobj=archive) as stream:
            for member in stream:
                name = member.name.rstrip("/")
                if member.isdir():
                    continue
                if not member.isfile() or member.size > 16 * 1024 * 1024 or name not in objects or name in seen:
                    raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
                mode, oid = objects[name]
                data = stream.extractfile(member).read()
                if hashlib.sha256(data).hexdigest() != hashes[oid]:
                    raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o755 if mode == "100755" else 0o644)
                seen.add(name)
    if seen != set(objects):
        raise OperationsAcceptanceRefusal("isolated_candidate_unqualified")


CONTAINER_PROGRAM = r"""
import hashlib, json, os, pathlib, sys, xml.etree.ElementTree as ET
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
import pytest
if manifest["mode"] == "synthetic":
    os.environ.update({"YGG_SYNTHETIC_CHANNEL": manifest["channel"],
        "YGG_SYNTHETIC_RUN_ID": manifest["run"], "YGG_SYNTHETIC_RESULT": "/tmp/product.json"})
    nodes = ["/candidate/tests/operations/test_module_boundary_synthetic.py::test_synthetic_product_journey"]
else:
    nodes = ["/candidate/tests/operations/test_module_boundary_acceptance.py::" + case
             for case in manifest["cases"]]
code = pytest.main(["-p", "pytest_asyncio.plugin", "-p", "anyio.pytest_plugin", "--import-mode=importlib",
    "-q", *nodes, "--junitxml=/tmp/report.xml", "-o", "cache_dir=/tmp/pytest-cache",
    "--basetemp=/tmp/boundary-tests"])
verify()
if code:
    raise ValueError()
report = pathlib.Path("/tmp/report.xml").read_bytes()
cases = list(ET.fromstring(report).iter("testcase"))
if any(case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")):
    raise ValueError()
result = {"junit_sha256": hashlib.sha256(report).hexdigest(),
          "cases": {case.attrib["name"]: {"status": "passed", "seconds": float(case.attrib["time"])}
                    for case in cases}}
if len(result["cases"]) != len(cases):
    raise ValueError()
if manifest["mode"] == "synthetic":
    result["product"] = json.loads(pathlib.Path("/tmp/product.json").read_bytes())
print("YGG_MODULE_RESULT=" + json.dumps(result, sort_keys=True))
"""


def container_state(identifier, name, image, source, ownership_only=False):
    template = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
        '"network":{{json .HostConfig.NetworkMode}},"readonly":{{json .HostConfig.ReadonlyRootfs}},'
        '"capdrop":{{json .HostConfig.CapDrop}},"privileged":{{json .HostConfig.Privileged}},'
        '"security":{{json .HostConfig.SecurityOpt}},"tmpfs":{{json .HostConfig.Tmpfs}},'
        '"ports":{{json .HostConfig.PortBindings}},"mounts":{{json .Mounts}},'
        '"user":{{json .Config.User}},"owner":{{json (index .Config.Labels "io.yggdrasil.module-boundary")}},'
        '"state":{{json .State.Status}},"exit":{{json .State.ExitCode}}}')
    try:
        row = json.loads(command(["docker", "inspect", "--type", "container", "--format", template, identifier]))
        if row["id"] != identifier or row["name"] != "/" + name or row["owner"] != name:
            raise ValueError()
        if ownership_only:
            return row
        binds = [mount for mount in row["mounts"] if mount["Type"] == "bind"]
        if (row["image"] != image or row["network"] != "none" or row["readonly"] is not True
            or row["capdrop"] != ["ALL"] or row["privileged"] or row["ports"] or row["user"] != "65534:65534"
            or not any(value in {"no-new-privileges", "no-new-privileges:true"} for value in row["security"] or [])
            or set(row["tmpfs"] or {}) != {"/tmp"} or len(binds) != 1 or binds[0]["Source"] != str(source)
            or binds[0]["Destination"] != "/candidate" or binds[0]["RW"] is not False
            or any(m["Type"] not in {"bind", "tmpfs"} for m in row["mounts"])):
            raise ValueError()
        return row
    except (KeyError, TypeError, ValueError):
        raise OperationsAcceptanceRefusal("isolated_container_unqualified") from None


def _limit_output():
    resource.setrlimit(resource.RLIMIT_FSIZE, (2 * 1024 * 1024, 2 * 1024 * 1024))


def run_container(root, identity, run, channel, mode):
    revision, tree, image = identity["source_sha"], identity["resource_tree"], identity["api_image_id"]
    image_info = json.loads(command(["docker", "image", "inspect", "--format",
        '{"id":{{json .Id}},"revision":{{json (index .Config.Labels "org.opencontainers.image.revision")}},'
        '"digests":{{json .RepoDigests}},"volumes":{{json (index .Config "Volumes")}}}', image]))
    if (re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None or image_info.get("id") != image
        or image_info.get("revision") != revision or image_info.get("volumes")
        or not any(ref.endswith("@" + identity["image_digest"]) for ref in image_info.get("digests") or [])):
        raise OperationsAcceptanceRefusal("isolated_image_unqualified")
    # The lease executable is installed, root-owned and pinned. Never execute
    # a candidate script on the host, even if it is in the qualified Git tree.
    lease_oid = git_text(root, "rev-parse", PINNED_ROOT + ":" + LEASE_SCRIPT)
    lease_hash = hashlib.sha256(trusted_bytes(root, LEASE_SCRIPT)).hexdigest()
    if lease_hash != git_blob_hashes(root, [lease_oid])[lease_oid]:
        raise OperationsAcceptanceRefusal("host_producer_unqualified")
    started = time()
    name = "ygg-module-boundary-" + uuid4().hex
    with tempfile.TemporaryDirectory(prefix="module-boundary-") as directory:
        source = Path(directory) / "candidate"
        source.mkdir(mode=0o755)
        source.chmod(0o755)
        materialize(root, revision, source)
        # Ensure umask cannot hide directories from the unprivileged container.
        for directory_name, _, _ in os.walk(source):
            Path(directory_name).chmod(0o755)
        try:
            identifier = command(["docker", "create", "--pull=never", "--interactive", "--name", name,
                "--label", "io.yggdrasil.module-boundary=" + name, "--network", "none", "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--no-healthcheck",
                "--log-driver", "none", "--memory", "2g", "--pids-limit", "256", "--user", "65534:65534",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g,mode=1777", "--mount",
                f"type=bind,src={source},dst=/candidate,readonly", "--entrypoint", "/usr/bin/env",
                image, "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp",
                "PYTHONPATH=/candidate", "PYTHONSAFEPATH=1", "PYTHONDONTWRITEBYTECODE=1",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "STORE_BACKEND=memory", "PKM_ENVIRONMENT=" + channel,
                "LLM_PROVIDER=mock", "LLM_FORCE_PROVIDER=mock", "LLM_FORCE_MODEL=mock",
                "EMBED_PRIMARY_PROVIDER=mock", "EMBED_PROFILE=deterministic", "python", "-I", "-B", "-c",
                CONTAINER_PROGRAM]).strip()
        except OperationsAcceptanceRefusal:
            raise OperationsAcceptanceRefusal("host_synthetic_uncertain") from None
        if re.fullmatch(r"[0-9a-f]{64}", identifier) is None:
            raise OperationsAcceptanceRefusal("host_synthetic_uncertain")
        container_state(identifier, name, image, source, ownership_only=True)
        try:
            container_state(identifier, name, image, source)
            manifest = {key: identity[key] for key in ("resource_hashes", "producer_hashes")}
            manifest.update(mode=mode, channel=channel, run=synthetic_run(run, channel), cases=CASES)
            argv = [sys.executable, "-I", "-B", str(root / LEASE_SCRIPT), "--resource", "pytest-not-pg",
                    "--execution-id", "module-boundary-" + revision[:12], "--wait-seconds", "120", "--",
                    "docker", "start", "--attach", "--interactive", identifier]
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                try:
                    result = subprocess.run(argv, cwd=root, env=ENV, input=json.dumps(manifest).encode(),
                        stdout=stdout, stderr=stderr, timeout=720, check=False, preexec_fn=_limit_output)
                except (OSError, subprocess.TimeoutExpired):
                    raise OperationsAcceptanceRefusal("host_synthetic_uncertain") from None
                stdout.seek(0)
                data = stdout.read(2 * 1024 * 1024 + 1)
            row = container_state(identifier, name, image, source)
            lines = [line.removeprefix(b"YGG_MODULE_RESULT=") for line in data.splitlines()
                     if line.startswith(b"YGG_MODULE_RESULT=")]
            if result.returncode or row["state"] != "exited" or row["exit"] != 0 or len(lines) != 1 or len(data) > 2 * 1024 * 1024:
                raise OperationsAcceptanceRefusal("host_synthetic_failed")
            try:
                evidence = json.loads(lines[0])
                if re.fullmatch(r"[0-9a-f]{64}", evidence["junit_sha256"]) is None:
                    raise ValueError()
                cases = evidence["cases"]
                expected = set(CASES) if mode == "isolate" else {"test_synthetic_product_journey"}
                if set(cases) != expected or any(
                    case["status"] != "passed" or not math.isfinite(case["seconds"]) or case["seconds"] < 0
                    for case in cases.values()
                ):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise OperationsAcceptanceRefusal("isolated_inventory_incomplete") from None
        finally:
            container_state(identifier, name, image, source, ownership_only=True)
            command(["docker", "rm", "--force", identifier])
    common = {"source_sha": revision, "resource_tree": tree, "image_id": image,
              "isolation": "network-none-readonly-tmpfs", "started_at": started, "finished_at": time(),
              "junit_sha256": evidence["junit_sha256"]}
    if mode == "isolate":
        return {"status": "ISOLATED_PASS", **common, "cases": evidence["cases"]}
    return {"status": "SYNTHETIC_PASS", **common, "result": evidence["product"]}


def host_response(channel, operation, run, revision, stage, binding, root):
    identity, pg, launch = qualify_host(channel, operation, revision, root)
    qualified = host_binding(identity, pg, launch)
    if ((stage == "observe" and binding != qualified)
        or (stage in ("isolate", "synthetic") and
            binding[(0 if channel == "test" else 64):(64 if channel == "test" else 128)] != qualified)):
        raise OperationsAcceptanceRefusal("host_qualification_changed")
    proof = None
    if stage == "observe":
        proof = {"kind": "running_services", "identity_sha256": digest(identity), "launch_sha256": digest(launch)}
    elif stage in ("isolate", "synthetic"):
        proof = run_container(root, identity, run, channel, stage)
    if qualify_host(channel, operation, revision, root) != (identity, pg, launch):
        raise OperationsAcceptanceRefusal("host_qualification_changed")
    return {"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
            "revision": revision, "stage": stage, "binding": binding, "status": "qualified",
            "identity": identity, "pg": pg, "launch": launch, "proof": proof}


def serve(channel, operation, run, revision, stage, binding, root):
    """Return only fixed refusal codes or the authenticated observation."""
    allowed = {"host_launch_unqualified", "host_producer_unqualified", "host_native_unqualified",
        "host_synthetic_unqualified", "host_synthetic_uncertain", "host_synthetic_failed",
        "host_pair_unqualified", "host_qualification_changed", "isolated_execution_uncertain",
        "isolated_execution_failed", "isolated_container_unqualified", "isolated_inventory_incomplete",
        "isolated_image_unqualified", "isolated_candidate_unqualified"}
    try:
        return host_response(channel, operation, run, revision, stage, binding, root)
    except OperationsAcceptanceRefusal as exc:
        return {"status": "BLOCKED", "reason": exc.reason if exc.reason in allowed else "host_native_unqualified"}
    except Exception:
        return {"status": "BLOCKED", "reason": "host_native_unqualified"}
