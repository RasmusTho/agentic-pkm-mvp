"""Fixed SSH transport; guest Git code never runs with host privileges."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shlex
import subprocess
import tempfile
from typing import Any
from uuid import UUID

from app.ops.operations_acceptance import OperationsAcceptanceRefusal
from tests.operations.module_boundary_transport import ROUTES, _unique_object

SCHEMA = "module-boundary-host-observation.v1"
READER_PATH = "tests/operations/module_boundary_host_reader.py"
READER_SHA256 = "4108783395fd4ae1ab5a954852f456faa16c2f9cffd1e18706ff50c92132d695"
BOOT_FAILURES = frozenset("host_boot_" + phase for phase in
                          ("arguments", "config", "installed_reader", "operator_reader"))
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


# Only the separately pinned operator reader is executed with host authority.
# The guest's candidate tree is never imported or executed by this bootstrap.
BOOTSTRAP = r"""
import base64, hashlib, importlib.abc, importlib.util, json, os, re, socket, stat, sys
from pathlib import Path
from uuid import UUID
phase = "arguments"
try:
    channel, operation, run, revision, stage, binding, encoded_reader = sys.argv[1:]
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
    os.environ.clear()
    os.environ.update({"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    namespaces = ("app", "mimer_runtime", "llm_contract", "scripts")
    class InstalledLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] not in namespaces:
                return None
            if fullname.split(".")[0] == "scripts" and fullname not in ("scripts", "scripts.yaml_roundtrip"):
                raise ModuleNotFoundError(fullname)
            base = root.joinpath(*fullname.split("."))
            package = base.is_dir()
            source = base / "__init__.py" if package else base.with_suffix(".py")
            if not package and not source.is_file():
                raise ModuleNotFoundError(fullname)
            return importlib.util.spec_from_loader(fullname, self, is_package=package)
        def create_module(self, spec):
            return None
        def exec_module(self, module):
            base = root.joinpath(*module.__name__.split("."))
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
                if (not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024 or info.st_uid != 0
                    or info.st_mode & 0o022 or info.st_nlink != 1):
                    raise ValueError()
                data = stream.read()
            for parent in source.parents:
                info = parent.stat()
                if info.st_uid != 0 or info.st_mode & 0o022:
                    raise ValueError()
                if parent == root:
                    break
            module.__file__ = str(source)
            exec(compile(data, str(source), "exec"), module.__dict__)
    phase = "installed_reader"
    if any(name.split(".")[0] in namespaces for name in sys.modules):
        raise ValueError()
    sys.meta_path.insert(0, InstalledLoader())
    phase = "operator_reader"
    reader = base64.b64decode(encoded_reader, validate=True)
    if len(reader) > 65536 or hashlib.sha256(reader).hexdigest() != "7ce5dea87bcc2d02b893eee7f559de7d931e25eb4c8a3ec682a8e0d7bdf12788":
        raise ValueError()
    scope = {"__name__": "pinned_operator_reader"}
    exec(compile(reader, "<pinned-operator-reader>", "exec"), scope)
    print(json.dumps(scope["serve"](channel, operation, run, revision, stage, binding, root), sort_keys=True))
except Exception:
    print(json.dumps({"status": "BLOCKED", "reason": "host_boot_" + phase}))
    sys.exit(1)
""".replace("7ce5dea87bcc2d02b893eee7f559de7d931e25eb4c8a3ec682a8e0d7bdf12788", READER_SHA256)


def reader_payload(revision: str) -> str:
    """Read only the operator checkout's pinned Git blob, never guest bytes."""
    root = Path(__file__).resolve().parents[2]
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        def git(*args):
            return subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false", "-C", str(root),
                *args], env=env, capture_output=True, check=True, timeout=30).stdout
        if git("rev-parse", "HEAD").decode().strip() != revision:
            raise ValueError()
        data = git("show", revision + ":" + READER_PATH)
        if hashlib.sha256(data).hexdigest() != READER_SHA256:
            raise ValueError()
        return base64.b64encode(data).decode("ascii")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise OperationsAcceptanceRefusal("host_producer_unqualified") from None


def _limit_output() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (2 * 1024 * 1024, 2 * 1024 * 1024))


def host_transport(channel: str, operation: str, run: str, revision: str,
                   stage: str, binding: str = "none") -> dict[str, Any]:
    arguments(channel, operation, run, revision, stage, binding)
    remote = shlex.join(["sudo", "-n", "/opt/yggdrasil/bws-deploy-runtime/bin/python",
                         "-I", "-B", "-c", BOOTSTRAP, channel, operation, run, revision, stage, binding,
                         reader_payload(revision)])
    if len(remote.encode()) >= 100_000:
        raise OperationsAcceptanceRefusal("native_route_arguments_invalid")
    environment = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "SSH_AUTH_SOCK")
                   if key in os.environ}
    argv = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
            "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1", "--", ROUTES[channel], remote]
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, env=environment, stdout=stdout, stderr=stderr,
                                    timeout=1500 if stage in ("isolate", "synthetic") else 600,
                                    check=False, preexec_fn=_limit_output)
            stdout.seek(0)
            stderr.seek(0)
            output = stdout.read(2 * 1024 * 1024 + 1)
            errors = stderr.read(2 * 1024 * 1024 + 1)
        if errors or len(output) > 2 * 1024 * 1024:
            raise ValueError()
        envelope = json.loads(output, object_pairs_hook=_unique_object)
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
