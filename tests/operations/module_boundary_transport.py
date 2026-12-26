"""Fixed, authenticated native observation routes for split TARS placement.

The SSH peer runs only the candidate's read-only observer. No command, code,
result file, port, or host is accepted from an operator.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any
from uuid import UUID

from app.ops.operations_acceptance import OperationsAcceptanceRefusal, digest

ROUTES = {"test": "ygg-test", "dev": "ygg-dev"}
SCHEMA = "module-boundary-native-observation.v1"

# This fixed bootstrap runs under the existing native operator authority.
# It checks the guest and its root-owned channel configuration, then loads
# repository Python only from bytes matching the requested Git tree. In
# particular, ignored modules and stale bytecode cannot shadow the candidate.
BOOTSTRAP = r"""
import hashlib, importlib.abc, importlib.util, io, json, os, re, socket, stat, subprocess, sys, tarfile, tempfile
from pathlib import Path
from uuid import UUID, uuid5
try:
    channel, operation, run, revision, stage, binding = sys.argv[1:]
    if (channel not in ("test", "dev") or socket.gethostname().split(".")[0] != "ygg-" + channel
        or str(UUID(operation)) != operation or str(UUID(run)) != run
        or re.fullmatch(r"[0-9a-f]{40}", revision) is None
        or stage not in ("qualify", "observe", "isolate")
        or (stage == "qualify" and binding != "none")
        or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)
        or (stage == "isolate" and (channel != "test" or re.fullmatch(r"[0-9a-f]{128}", binding) is None))
        or os.geteuid() != 0):
        raise ValueError()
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
    def git(directory, *args):
        return subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null", "-C", str(directory), *args],
            env=env, capture_output=True, check=True, timeout=120).stdout

    namespaces = ("app", "tests", "mimer_runtime", "llm_contract", "scripts")
    script_modules = ("scripts", "scripts.yaml_roundtrip")
    class RepositoryLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def __init__(self, directory, installed):
            self.directory, self.installed = directory, installed
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] not in namespaces:
                return None
            # Only the shared YAML helper is admitted from the scripts package.
            if fullname.split(".")[0] == "scripts" and fullname not in script_modules:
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
                    or (self.installed and (info.st_uid != 0 or info.st_mode & 0o022))):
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
    if any(name.split(".")[0] in namespaces for name in sys.modules):
        raise ValueError()
    installed_loader = RepositoryLoader(root, True)
    sys.meta_path.insert(0, installed_loader)
    # This is the existing root-owned native reader, not candidate code.
    from app.ops.native_operations_acceptance_runner import NativeChannel
    from app.ops.operations_acceptance import digest
    from app.ops.postgres_deploy_linux import LinuxConfig
    native = NativeChannel(channel, operation)
    config = LinuxConfig.load(channel, require_runtime_env=False)
    current = config.journal.read()
    if current is None:
        raise ValueError()
    if current.operation_id == operation:
        _, identity = native.candidate_identity()
        native.identity = identity
    else:
        expected = str(uuid5(UUID(operation), "native-operations-acceptance.v1:backend-wsp-restart"))
        if current.operation_id != expected:
            raise ValueError()
        native._retained_admission(config)
        identity = native.identity
    if (identity is None or identity["source_sha"] != revision or identity["operation_id"] != operation
        or identity["execution_kind"] != "deployed" or config.root != root):
        raise ValueError()
    installed = {"identity": identity, "restart": native.restart_binding,
                 "binding_sha256": digest(native.observe()["binding"])}
    # Only now materialize the exact native-authorized Git tree. No fetch,
    # checkout, reset or write is performed in the deployed repository.
    with tempfile.TemporaryDirectory(prefix="ygg-native-candidate-") as directory:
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
        sys.meta_path.remove(installed_loader)
        for name in list(sys.modules):
            if name.split(".")[0] in namespaces:
                del sys.modules[name]
        sys.meta_path.insert(0, RepositoryLoader(snapshot, False))
        from tests.operations.module_boundary_transport import native_endpoint
        native_endpoint(channel, operation, run, revision, stage, binding, installed)
except Exception:
    print(json.dumps({"status": "BLOCKED", "reason": "native_route_unqualified"}))
    sys.exit(1)
"""


def _arguments(channel: str, operation: str, run: str, revision: str,
               stage: str, binding: str) -> None:
    try:
        if (channel not in ROUTES or str(UUID(operation)) != operation or str(UUID(run)) != run
            or re.fullmatch(r"[0-9a-f]{40}", revision) is None or stage not in ("qualify", "observe", "isolate")
            or (stage == "qualify" and binding != "none")
            or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)
            or (stage == "isolate" and (channel != "test" or re.fullmatch(r"[0-9a-f]{128}", binding) is None))):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise OperationsAcceptanceRefusal("native_route_arguments_invalid") from None


def native_transport(channel: str, operation: str, run: str, revision: str,
                     stage: str, binding: str = "none") -> dict[str, Any]:
    """Use one fixed command on the pinned SSH host; never accept result files."""
    _arguments(channel, operation, run, revision, stage, binding)
    remote = shlex.join(["sudo", "-n", "/opt/yggdrasil/bws-deploy-runtime/bin/python",
                         "-I", "-B", "-c", BOOTSTRAP, channel, operation, run, revision, stage, binding])
    environment = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "SSH_AUTH_SOCK")
                   if key in os.environ}
    argv = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
            "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1", "--", ROUTES[channel], remote]
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, env=environment,
                                capture_output=True, text=True, timeout=900 if stage == "isolate" else 240, check=False)
        if result.returncode or result.stderr or len(result.stdout) > 2 * 1024 * 1024:
            raise ValueError()
        envelope = json.loads(result.stdout, object_pairs_hook=_unique_object)
        expected = {"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
                    "revision": revision, "stage": stage, "binding": binding, "status": "qualified"}
        if set(envelope) != set(expected) | {"identity", "pg", "restart", "observation_sha256", "proof"} or any(
            envelope[key] != value for key, value in expected.items()
        ):
            raise ValueError()
        return envelope
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise OperationsAcceptanceRefusal("native_route_unavailable_or_unqualified") from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def qualification_binding(identity: dict[str, Any], pg: dict[str, Any], restart: Any,
                          observation_sha256: str) -> str:
    return digest({"identity": identity, "pg": pg, "restart": restart,
                   "observation_sha256": observation_sha256})


def native_endpoint(channel: str, operation: str, run: str, revision: str,
                    stage: str, binding: str, installed: dict[str, Any]) -> None:
    """Fixed native reader; all effects are scoped selection and source reads."""
    from tests.operations import module_boundary_acceptance as acceptance

    _arguments(channel, operation, run, revision, stage, binding)
    native = acceptance.NativeChannel(channel, operation)
    native_root, identity = acceptance.qualified_identity(native)
    snapshot = Path(__file__).resolve().parents[2]
    acceptance.require_local_candidate(snapshot, revision)
    if (identity["source_sha"] != revision or identity["operation_id"] != operation
        or identity != installed["identity"] or native.restart_binding != installed["restart"]):
        raise OperationsAcceptanceRefusal("native_candidate_mismatch")
    pg = acceptance.existing_pg_evidence(native, identity)
    observation = acceptance.qualify_observation(acceptance.native_probe(native, identity), identity)
    if digest(observation["binding"]) != installed["binding_sha256"]:
        raise OperationsAcceptanceRefusal("native_qualification_changed")
    observation_sha256 = digest(observation)
    restart = native.restart_binding
    qualified = qualification_binding(identity, pg, restart, observation_sha256)
    proof = None
    if stage == "isolate":
        if binding[:64] != qualified:
            raise OperationsAcceptanceRefusal("native_qualification_changed")
        proof = acceptance.run_isolated(snapshot, identity, lease_root=native_root)
    elif stage == "observe":
        if binding != qualified:
            raise OperationsAcceptanceRefusal("native_qualification_changed")
        port = {"test": 18002, "dev": 18001}[channel]
        with acceptance.httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60,
                                    trust_env=False, follow_redirects=False) as client:
            proof = acceptance.native_observation(native, identity, client, run, observation_sha256)
    if stage in ("observe", "isolate"):
        _, current = acceptance.qualified_identity(native)
        acceptance.require_same_candidate(identity, current, channel)
        after = acceptance.qualify_observation(acceptance.native_probe(native, current), current)
        if native.restart_binding != restart or digest(after["binding"]) != installed["binding_sha256"]:
            raise OperationsAcceptanceRefusal("native_qualification_changed")
    print(json.dumps({"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
        "revision": revision, "stage": stage, "binding": binding, "status": "qualified",
        "identity": identity, "pg": pg, "restart": restart,
        "observation_sha256": observation_sha256, "proof": proof}, sort_keys=True))
