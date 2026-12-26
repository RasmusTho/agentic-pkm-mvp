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
import hashlib, importlib.abc, importlib.util, json, os, re, socket, stat, subprocess, sys
from pathlib import Path
from uuid import UUID
try:
    channel, operation, run, revision, stage, binding = sys.argv[1:]
    if (channel not in ("test", "dev") or socket.gethostname().split(".")[0] != "ygg-" + channel
        or str(UUID(operation)) != operation or str(UUID(run)) != run
        or re.fullmatch(r"[0-9a-f]{40}", revision) is None
        or stage not in ("qualify", "observe")
        or (stage == "qualify" and binding != "none")
        or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)):
        raise ValueError()
    config = Path("/etc/yggdrasil/bws-deploy") / (channel + ".json")
    if any(p.is_symlink() for p in config.parents):
        raise ValueError()
    fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1 or info.st_size > 65536):
            raise ValueError()
        root = Path(json.load(stream)["root"])
    if not root.is_absolute() or root.resolve() != root or os.geteuid() != 0:
        raise ValueError()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    def git(*args):
        return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
            env=env, capture_output=True, check=True, timeout=60).stdout
    if git("rev-parse", "HEAD").decode().strip() != revision or git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError()
    namespaces = ("app", "tests", "mimer_runtime", "llm_contract")
    files, packages = {}, set(namespaces)
    for row in filter(None, git("ls-tree", "-rz", revision, "--", *namespaces).decode().split("\0")):
        header, name = row.split("\t", 1)
        mode, kind, oid = header.split()
        if not name.endswith(".py"):
            continue
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError()
        parts = name[:-3].split("/")
        if parts[-1] == "__init__":
            parts.pop()
            package = True
        else:
            package = False
        module = ".".join(parts)
        files[module] = (name, oid, package)
        packages.update(".".join(parts[:i]) for i in range(1, len(parts)))
    if any(name.split(".")[0] in namespaces for name in sys.modules):
        raise ValueError()
    class CandidateLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] not in namespaces:
                return None
            if fullname not in files and fullname not in packages:
                raise ModuleNotFoundError(fullname)
            return importlib.util.spec_from_loader(fullname, self, is_package=(
                files[fullname][2] if fullname in files else True))
        def create_module(self, spec):
            return None
        def exec_module(self, module):
            name = module.__name__
            if name not in files:
                module.__path__ = [str(root.joinpath(*name.split(".")))]
                return
            relative, oid, package = files[name]
            path = root / relative
            if path.resolve() != path:
                raise ValueError()
            data = path.read_bytes()
            if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != oid:
                raise ValueError()
            module.__file__ = str(path)
            if package:
                module.__path__ = [str(path.parent)]
            exec(compile(data, str(path), "exec"), module.__dict__)
    sys.meta_path.insert(0, CandidateLoader())
    from tests.operations.module_boundary_transport import native_endpoint
    native_endpoint(channel, operation, run, revision, stage, binding)
except Exception:
    print(json.dumps({"status": "BLOCKED", "reason": "native_route_unqualified"}))
    sys.exit(1)
"""


def _arguments(channel: str, operation: str, run: str, revision: str,
               stage: str, binding: str) -> None:
    try:
        if (channel not in ROUTES or str(UUID(operation)) != operation or str(UUID(run)) != run
            or re.fullmatch(r"[0-9a-f]{40}", revision) is None or stage not in ("qualify", "observe")
            or (stage == "qualify" and binding != "none")
            or (stage == "observe" and re.fullmatch(r"[0-9a-f]{64}", binding) is None)):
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
                                capture_output=True, text=True, timeout=240, check=False)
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
                    stage: str, binding: str) -> None:
    """Fixed native reader; all effects are scoped selection and source reads."""
    from tests.operations import module_boundary_acceptance as acceptance

    _arguments(channel, operation, run, revision, stage, binding)
    native = acceptance.NativeChannel(channel, operation)
    root, identity = acceptance.qualified_identity(native)
    acceptance.require_local_candidate(root, revision)
    if identity["source_sha"] != revision or identity["operation_id"] != operation:
        raise OperationsAcceptanceRefusal("native_candidate_mismatch")
    pg = acceptance.existing_pg_evidence(native, identity)
    observation = acceptance.qualify_observation(acceptance.native_probe(native, identity), identity)
    observation_sha256 = digest(observation)
    restart = native.restart_binding
    qualified = qualification_binding(identity, pg, restart, observation_sha256)
    proof = None
    if stage == "observe":
        if binding != qualified:
            raise OperationsAcceptanceRefusal("native_qualification_changed")
        port = {"test": 18002, "dev": 18001}[channel]
        with acceptance.httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60,
                                    trust_env=False, follow_redirects=False) as client:
            proof = acceptance.native_observation(native, identity, client, run, observation_sha256)
        _, current = acceptance.qualified_identity(native)
        acceptance.require_same_candidate(identity, current, channel)
        if native.restart_binding != restart:
            raise OperationsAcceptanceRefusal("native_qualification_changed")
    print(json.dumps({"schema": SCHEMA, "channel": channel, "operation": operation, "run": run,
        "revision": revision, "stage": stage, "binding": binding, "status": "qualified",
        "identity": identity, "pg": pg, "restart": restart,
        "observation_sha256": observation_sha256, "proof": proof}, sort_keys=True))
