"""Fixed SSH transport for the per-host disposable acceptance profile."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from typing import Any
from uuid import UUID

from app.ops.operations_acceptance import OperationsAcceptanceRefusal
from tests.operations.module_boundary_transport import ROUTES, _unique_object

SCHEMA = "module-boundary-host-observation.v1"
BOOT_FAILURES = frozenset("host_boot_" + phase for phase in
                          ("arguments", "config", "installed_reader", "native_record",
                           "launch", "snapshot", "candidate"))
# The remote endpoint may return only these fixed, content-free refusals.
HOST_FAILURES = BOOT_FAILURES | frozenset({
    "host_launch_unqualified", "host_producer_unqualified", "host_native_unqualified",
    "host_synthetic_unqualified", "host_synthetic_uncertain", "host_synthetic_failed",
    "host_pair_unqualified", "host_qualification_changed", "isolated_execution_uncertain",
    "isolated_execution_failed", "isolated_container_unqualified", "isolated_inventory_incomplete",
    "isolated_image_unqualified", "isolated_candidate_unqualified",
})


def arguments(channel: str, operation: str, run: str, revision: str,
              stage: str, binding: str) -> None:
    try:
        if (channel not in ROUTES or str(UUID(operation)) != operation or str(UUID(run)) != run
            or re.fullmatch(r"[0-9a-f]{40}", revision) is None
            or stage not in ("qualify", "observe", "isolate", "synthetic")
            or (stage == "qualify" and binding != "none")
            or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)
            or (stage in ("isolate", "synthetic") and re.fullmatch(r"[0-9a-f]{128}", binding) is None)
            or (stage == "isolate" and channel != "test")):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise OperationsAcceptanceRefusal("native_route_arguments_invalid") from None


# Runs as the installed root-owned reader. Candidate Python is loaded only
# from a private, byte-verified Git snapshot. No caller-supplied paths or code.
BOOTSTRAP = r"""
import hashlib, importlib.abc, importlib.util, io, json, os, re, socket, stat, subprocess, sys, tarfile, tempfile
from pathlib import Path
from uuid import UUID
phase = "arguments"
try:
    channel, operation, run, revision, stage, binding = sys.argv[1:]
    if (channel not in ("test", "dev") or socket.gethostname().split(".")[0] != "ygg-" + channel
        or str(UUID(operation)) != operation or str(UUID(run)) != run
        or re.fullmatch(r"[0-9a-f]{40}", revision) is None or os.geteuid() != 0
        or stage not in ("qualify", "observe", "isolate", "synthetic")
        or (stage == "qualify" and binding != "none")
        or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)
        or (stage in ("isolate", "synthetic") and re.fullmatch(r"[0-9a-f]{128}", binding) is None)
        or (stage == "isolate" and channel != "test")):
        raise ValueError()
    phase = "config"
    config_path = Path("/etc/yggdrasil/bws-deploy") / (channel + ".json")
    if any(p.is_symlink() for p in config_path.parents):
        raise ValueError()
    fd = os.open(config_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1 or info.st_size > 65536):
            raise ValueError()
        root = Path(json.load(stream)["root"])
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    os.environ.clear()
    os.environ.update(env)
    def git(directory, *args):
        return subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null", "-C", str(directory), *args],
            env=env, capture_output=True, check=True, timeout=120).stdout

    namespaces = ("app", "tests", "mimer_runtime", "llm_contract", "scripts")
    class RepositoryLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def __init__(self, directory, installed):
            self.directory, self.installed = directory, installed
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] not in namespaces:
                return None
            if fullname.split(".")[0] == "scripts" and fullname not in ("scripts", "scripts.yaml_roundtrip"):
                raise ModuleNotFoundError(fullname)
            base = self.directory.joinpath(*fullname.split("."))
            package = base.is_dir()
            source = base / "__init__.py" if package else base.with_suffix(".py")
            if not package and not source.is_file():
                raise ModuleNotFoundError(fullname)
            return importlib.util.spec_from_loader(fullname, self, is_package=package)
        def create_module(self, spec):
            return None
        def exec_module(self, module):
            base = self.directory.joinpath(*module.__name__.split("."))
            package = base.is_dir()
            source = base / "__init__.py" if package else base.with_suffix(".py")
            if source.resolve() != source:
                raise ValueError()
            if package:
                module.__path__ = [str(base)]
            if not source.exists() and package:
                return
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024
                    or (self.installed and (info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1))):
                    raise ValueError()
                data = stream.read()
            if self.installed:
                for parent in source.parents:
                    info = parent.stat()
                    if info.st_uid != 0 or info.st_mode & 0o022:
                        raise ValueError()
                    if parent == self.directory:
                        break
            module.__file__ = str(source)
            exec(compile(data, str(source), "exec"), module.__dict__)
    phase = "installed_reader"
    if any(name.split(".")[0] in namespaces for name in sys.modules):
        raise ValueError()
    installed_loader = RepositoryLoader(root, True)
    sys.meta_path.insert(0, installed_loader)
    from app.ops.native_operations_acceptance_runner import NativeChannel
    from app.ops.postgres_deploy_linux import LinuxConfig
    phase = "native_record"
    native = NativeChannel(channel, operation)
    actual_root, receipt, plan = native._native()
    if actual_root != root or plan["revision"] != revision or receipt["operation_id"] != operation:
        raise ValueError()
    phase = "launch"
    pinned = "a73d399a334308ddd99cfbe111c70af6be5ba9a7"
    launch = {"Dockerfile": (pinned, "d204ad2c24c47c2b5378f6a17345384ad6d4fa05"),
              "docker-compose.yaml": ("03a8ce561753633544608170732ba37e6fa5f1b7", "a5a1bb40a88430c00f05b633d5cfca29db8bdb7b")}
    if git(root, "rev-parse", "HEAD").decode().strip() != pinned:
        raise ValueError()
    for name, (commit, oid) in launch.items():
        path = root / name
        if path.resolve() != path or git(root, "rev-parse", commit + ":" + name).decode().strip() != oid:
            raise ValueError()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
                raise ValueError()
            data = stream.read()
        if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != oid:
            raise ValueError()
    phase = "snapshot"
    with tempfile.TemporaryDirectory(prefix="ygg-host-candidate-") as directory:
        snapshot = Path(directory).resolve() / "candidate"
        snapshot.mkdir(mode=0o700)
        objects = {}
        for record in filter(None, git(root, "ls-tree", "-rz", revision).decode().split("\0")):
            header, name = record.split("\t", 1)
            mode, kind, oid = header.split()
            path = Path(name)
            if (mode not in ("100644", "100755") or kind != "blob" or path.is_absolute()
                or ".." in path.parts or ".git" in path.parts):
                raise ValueError()
            objects[name] = (mode, oid)
        archive = git(root, "archive", "--format=tar", revision)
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
                target = snapshot / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o755 if mode == "100755" else 0o644)
                seen.add(name)
        if seen != set(objects):
            raise ValueError()
        git(snapshot, "init", "-q", "--template=")
        object_dir = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
        (snapshot / ".git/objects/info/alternates").write_text(object_dir + "\n")
        git(snapshot, "update-ref", "--no-deref", "HEAD", revision)
        git(snapshot, "read-tree", revision)
        if git(snapshot, "status", "--porcelain", "--untracked-files=normal"):
            raise ValueError()
        phase = "candidate"
        sys.meta_path.remove(installed_loader)
        for name in list(sys.modules):
            if name.split(".")[0] in namespaces:
                del sys.modules[name]
        sys.meta_path.insert(0, RepositoryLoader(snapshot, False))
        from tests.operations.module_boundary_hosts import host_endpoint
        host_endpoint(channel, operation, run, revision, stage, binding, root, snapshot)
except Exception:
    print(json.dumps({"status": "BLOCKED", "reason": "host_boot_" + phase}))
    sys.exit(1)
"""


def host_transport(channel: str, operation: str, run: str, revision: str,
                   stage: str, binding: str = "none") -> dict[str, Any]:
    arguments(channel, operation, run, revision, stage, binding)
    remote = shlex.join(["sudo", "-n", "/opt/yggdrasil/bws-deploy-runtime/bin/python",
                         "-I", "-B", "-c", BOOTSTRAP, channel, operation, run, revision, stage, binding])
    # Linux limits each shell argument to 128 KiB; leave room for shell and SSH.
    if len(remote.encode()) >= 100_000:
        raise OperationsAcceptanceRefusal("native_route_arguments_invalid")
    environment = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "SSH_AUTH_SOCK")
                   if key in os.environ}
    argv = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
            "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1", "--", ROUTES[channel], remote]
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, env=environment, capture_output=True,
                                text=True, timeout=1500 if stage in ("isolate", "synthetic") else 600,
                                check=False)
        if result.stderr or len(result.stdout) > 2 * 1024 * 1024:
            raise ValueError()
        envelope = json.loads(result.stdout, object_pairs_hook=_unique_object)
        if (set(envelope) == {"status", "reason"} and envelope["status"] == "BLOCKED"
            and envelope["reason"] in HOST_FAILURES):
            raise OperationsAcceptanceRefusal(envelope["reason"])
        expected = {"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
                    "revision": revision, "stage": stage, "binding": binding, "status": "qualified"}
        if result.returncode or set(envelope) != set(expected) | {"identity", "pg", "launch", "proof"} or any(
            envelope[key] != value for key, value in expected.items()
        ):
            raise ValueError()
        return envelope
    except OperationsAcceptanceRefusal:
        raise
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise OperationsAcceptanceRefusal("native_route_unavailable_or_unqualified") from None
