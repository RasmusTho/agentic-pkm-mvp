"""Contract tests for the per-host disposable acceptance route."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.ops.operations_acceptance import OperationsAcceptanceRefusal
from tests.operations import module_boundary_acceptance as acceptance
from tests.operations import module_boundary_host_transport as transport
from tests.operations import module_boundary_hosts as hosts
from tests.operations.test_module_boundary_acceptance import identity


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(root, message):
    _git(root, "add", ".")
    _git(root, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _synthetic_root(tmp_path, monkeypatch):
    """Use real Git objects and file modes; simulate root ownership on this host."""
    root = tmp_path.resolve() / "installed"
    root.mkdir()
    _git(root, "init", "-q")
    paths = (*hosts.PRODUCERS, "app/example.py", "mimer_runtime", "llm_contract", "companion-ui/companion-app",
             "schemas", "config", "configs", "vault", "docs/settings", "alembic.ini", "conftest.py", "pytest.ini",
             "pyproject.toml", "scripts/run_with_host_lease.py", "docker-compose.scalar-rollback.yml", "ops/scalar-rollback/nginx.conf",
             "docs/EPISODE_RESOLUTION_ENGINE/stream_registry.md", "tests/operations/module_boundary_acceptance.py")
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("services:\n  api:\n    command: [python, $$TEST]\n" if name == "docker-compose.yaml"
                        else "installed " + name + "\n")
    pinned = _commit(root, "installed")
    launch = {name: (pinned, _git(root, "rev-parse", "HEAD:" + name)) for name in hosts.LAUNCH}
    monkeypatch.setattr(hosts, "PINNED_ROOT", pinned)
    monkeypatch.setattr(hosts, "LAUNCH", launch)
    original_fstat, original_stat = os.fstat, Path.stat

    def as_root(info):
        fields = list(info)
        fields[4] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", lambda fd: as_root(original_fstat(fd)))
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: as_root(original_stat(path, **kwargs)))
    return root


def _pg(ident):
    return {"source_sha": ident["source_sha"], "image_digest": ident["image_digest"],
            "resource_tree": ident["resource_tree"], "app_image_id": ident["api_image_id"],
            "selected": 10, "passed": 10, "report_hash": "8" * 64}


def _launch():
    return {name: {"commit": commit, "blob": blob, "sha256": "9" * 64}
            for name, (commit, blob) in hosts.LAUNCH.items()}


def _synthetic_proof(ident, run, channel):
    selected = hosts.synthetic_run(run, channel)
    return {"status": "SYNTHETIC_PASS", "source_sha": ident["source_sha"],
            "resource_tree": ident["resource_tree"], "image_id": ident["api_image_id"],
            "isolation": "network-none-readonly-tmpfs", "started_at": 1, "finished_at": 2,
            "junit_sha256": "8" * 64, "result": {"channel": channel, "run_id": selected,
            "elapsed_seconds": 1.0, "source_sha256": {"read": "1" * 64, "edit_before": "2" * 64,
            "edit_after": "3" * 64}, "receipt_ref": selected + "-update",
            "receipt_sha256": ("4" if channel == "test" else "5") * 64,
            "receipt_retrieved": True, "projection_sha256": "6" * 64}}


def _fixture_hosts(tmp_path, monkeypatch):
    operations = {c: str(uuid4()) for c in ("test", "dev")}
    identities = {c: {**identity(c), "operation_id": operations[c]} for c in operations}
    calls = []
    failures = {}
    isolated = {"status": "ISOLATED_PASS", "source_sha": identities["test"]["source_sha"],
        "resource_tree": identities["test"]["resource_tree"], "image_id": identities["test"]["api_image_id"],
        "isolation": "network-none-readonly-tmpfs", "started_at": 1, "finished_at": 2,
        "junit_sha256": "8" * 64, "cases": {name: {"status": "passed", "seconds": 0.1}
                                            for name in acceptance.ISOLATED_CASES}}

    def qualify(channel, operation, revision, root, snapshot):
        assert operation == operations[channel] and revision == identities[channel]["source_sha"]
        return identities[channel], _pg(identities[channel]), _launch()

    def ssh(argv, **kwargs):
        assert argv[0] == "/usr/bin/ssh" and "StrictHostKeyChecking=yes" in argv
        assert "ForwardAgent=no" in argv and "ClearAllForwardings=yes" in argv
        assert len(argv[-1].encode()) < 100_000
        channel = {"ygg-test": "test", "ygg-dev": "dev"}[argv[-2]]
        remote = shlex.split(argv[-1])
        assert remote[:6] == ["sudo", "-n", "/opt/yggdrasil/bws-deploy-runtime/bin/python", "-I", "-B", "-c"]
        assert remote[6] == transport.BOOTSTRAP
        args = remote[7:]
        assert args[0] == channel
        calls.append((channel, args[4], args[2]))
        if failures.get("call") == (channel, args[4]):
            return subprocess.CompletedProcess(argv, 1, "", "")
        result = SimpleNamespace(stdout="")
        from contextlib import redirect_stdout
        import io
        stream = io.StringIO()
        with redirect_stdout(stream):
            hosts.host_endpoint(*args, tmp_path, tmp_path)
        result.stdout = stream.getvalue()
        return subprocess.CompletedProcess(argv, 0, result.stdout, "")

    def isolate(snapshot, ident, *, lease_root):
        assert lease_root == tmp_path
        assert calls[:2] == [("test", "qualify", calls[0][2]), ("dev", "qualify", calls[0][2])]
        return isolated

    def synthetic(snapshot, root, ident, run, channel):
        assert root == tmp_path
        return _synthetic_proof(ident, run, channel)

    monkeypatch.setattr(hosts, "qualify_host", qualify)
    monkeypatch.setattr(hosts, "run_synthetic", synthetic)
    monkeypatch.setattr(acceptance, "run_isolated", isolate)
    monkeypatch.setattr(transport, "subprocess", SimpleNamespace(run=ssh, DEVNULL=subprocess.DEVNULL,
        SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(acceptance, "require_local_candidate", lambda *_: identities["test"]["resource_tree"])
    monkeypatch.setattr(acceptance, "git_read", lambda *_: identities["test"]["source_sha"])
    monkeypatch.setattr(acceptance, "PRIVATE_ROOT", tmp_path)
    tmp_path.chmod(0o700)
    return operations, identities, calls, failures


def test_per_host_module_acceptance(tmp_path, monkeypatch, capsys):
    operations, identities, calls, _ = _fixture_hosts(tmp_path, monkeypatch)
    output = tmp_path / "receipt.json"
    monkeypatch.setattr(sys, "argv", ["module_boundary_hosts", "--test-operation", operations["test"],
                                     "--dev-operation", operations["dev"], "--output", str(output)])
    assert hosts.main() == 0
    summary = json.loads(capsys.readouterr().out)
    result = json.loads(output.read_text())
    assert summary == {"status": "PASS", "receipt_sha256": hosts.digest(result)}
    assert [(c, s) for c, s, _ in calls] == [
        ("test", "qualify"), ("dev", "qualify"), ("test", "isolate"),
        ("test", "synthetic"), ("dev", "synthetic"), ("test", "observe"), ("dev", "observe"),
        ("test", "qualify"), ("dev", "qualify")]
    assert len({run for _, _, run in calls}) == 1
    assert result == json.loads(output.read_text()) and stat.S_IMODE(output.stat().st_mode) == 0o600
    assert result["identities"] == identities and result["source_replays"] == 0
    assert set(result["test_isolated"]["cases"]) == set(acceptance.ISOLATED_CASES)
    assert result["synthetic"]["test"]["result"]["receipt_ref"] != result["synthetic"]["dev"]["result"]["receipt_ref"]
    assert set(result["direct_running"]) == set(result["original_native_pg"]) == {"test", "dev"}
    assert all(result["synthetic"][c]["result"]["projection_sha256"] for c in operations)


def test_per_host_module_refusal(tmp_path, monkeypatch):
    from copy import deepcopy
    real_git_read = acceptance.git_read
    operations, identities, calls, failures = _fixture_hosts(tmp_path, monkeypatch)
    run, revision = str(uuid4()), identities["test"]["source_sha"]
    binding = hosts.host_binding(identities["test"], _pg(identities["test"]), _launch())
    row = transport.host_transport("test", operations["test"], run, revision, "synthetic", binding + binding)
    for mutate in (
        lambda r: r.update(run=str(uuid4())),
        lambda r: r.update(channel="dev"),
        lambda r: r.update(operation=str(uuid4())),
        lambda r: r["identity"].update(api_container_id="9" * 64),
        lambda r: r["pg"].update(passed=0),
        lambda r: r["launch"]["Dockerfile"].update(blob="0" * 40),
        lambda r: r["proof"]["result"].update(channel="dev"),
        lambda r: r["proof"]["result"].pop("projection_sha256"),
        lambda r: r["proof"]["result"].update(receipt_retrieved=False),
        lambda r: r["proof"].update(image_id="sha256:" + "0" * 64),
    ):
        bad = deepcopy(row)
        mutate(bad)
        with pytest.raises(OperationsAcceptanceRefusal):
            hosts.qualified_response(bad, "test", operations["test"], run, revision, "synthetic", binding + binding)
    calls.clear()
    failures["call"] = ("dev", "qualify")
    output = tmp_path / "failed.json"
    with pytest.raises(OperationsAcceptanceRefusal):
        hosts.run_hosts(operations["test"], operations["dev"], tmp_path, output)
    assert [(c, s) for c, s, _ in calls] == [("test", "qualify"), ("dev", "qualify")]
    failures["call"] = ("dev", "synthetic")
    with pytest.raises(OperationsAcceptanceRefusal):
        hosts.run_hosts(operations["test"], operations["dev"], tmp_path, output)
    count = len(calls)
    failures.clear()
    with pytest.raises(OperationsAcceptanceRefusal, match="partial_run_requires_native_reconciliation"):
        hosts.run_hosts(operations["test"], operations["dev"], tmp_path, output, resume=True)
    assert len(calls) == count and not output.exists()
    with pytest.raises(OperationsAcceptanceRefusal):
        transport.host_transport("prod", operations["test"], run, revision, "qualify")

    calls.clear()
    saved = identities["dev"]["image_digest"]
    identities["dev"]["image_digest"] = "sha256:" + "0" * 64
    with pytest.raises(OperationsAcceptanceRefusal):
        hosts.run_hosts(operations["test"], operations["dev"], tmp_path, tmp_path / "crossed.json")
    assert [(c, stage) for c, stage, _ in calls] == [("test", "qualify"), ("dev", "qualify")]
    identities["dev"]["image_digest"] = saved
    monkeypatch.setattr(acceptance, "git_read", real_git_read)
    root = _synthetic_root(tmp_path, monkeypatch)
    installed = hosts.installed_launch(root)
    assert installed["Dockerfile"]["blob"] == hosts.LAUNCH["Dockerfile"][1]
    (root / "docker-compose.yaml").write_text("drift")
    with pytest.raises(OperationsAcceptanceRefusal, match="host_launch_unqualified"):
        hosts.installed_launch(root)
    (root / "docker-compose.yaml").write_text("services:\n  api:\n    command: [python, $$TEST]\n")
    (root / "Dockerfile").chmod(0o666)
    with pytest.raises(OperationsAcceptanceRefusal):
        hosts.installed_launch(root)
    (root / "Dockerfile").chmod(0o644)
    (root / "Dockerfile").rename(root / "original")
    (root / "Dockerfile").symlink_to(root / "original")
    with pytest.raises(OperationsAcceptanceRefusal):
        hosts.installed_launch(root)


def test_per_host_runner_contract(tmp_path, monkeypatch):
    root = _synthetic_root(tmp_path, monkeypatch)
    candidate = tmp_path.resolve() / "candidate"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(root), str(candidate)], check=True)
    (candidate / "Dockerfile").write_text("candidate Dockerfile\n")
    (candidate / "docker-compose.yaml").write_text("candidate Compose\n")
    revision = _commit(candidate, "candidate")
    native = hosts.HostChannel("test", str(uuid4()), candidate)
    resources, producers = native._resources(root, revision)
    assert producers["Dockerfile"] == hashlib.sha256(b"candidate Dockerfile\n").hexdigest()
    assert resources["app/example.py"]
    running = {"api": {"Config": {"Cmd": ["python", "$TEST"], "WorkingDir": "/app"},
                       "Image": "sha256:" + "f" * 64},
               "companion-ui": {"Config": {"WorkingDir": "/app/companion-ui/companion-app"}}}
    monkeypatch.setattr(native, "_running", lambda *_: running)
    receipt = {"pg_acceptance": {"app_image_id": "sha256:" + "f" * 64}}
    assert native._qualified_running(root, revision, "unused", receipt) == running
    running["api"]["Config"]["Cmd"] = ["unqualified"]
    with pytest.raises(OperationsAcceptanceRefusal, match="actual_native_program_or_image_mismatch"):
        native._qualified_running(root, revision, "unused", receipt)
    (root / hosts.PRODUCERS[-1]).write_text("changed")
    with pytest.raises(OperationsAcceptanceRefusal, match="host_producer_unqualified"):
        native._resources(root, revision)
    (root / hosts.PRODUCERS[-1]).write_text("installed " + hosts.PRODUCERS[-1] + "\n")
    (candidate / "Dockerfile").write_text("uncommitted")
    with pytest.raises(OperationsAcceptanceRefusal):
        native._resources(root, revision)
    _git(candidate, "restore", "Dockerfile")

    ident = {**identity(), "source_sha": revision, "resource_tree": _git(candidate, "rev-parse", "HEAD^{tree}"),
             "resource_hashes": resources, "producer_hashes": producers}
    run = str(uuid4())
    events = []
    original_run = subprocess.run

    def docker(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return json.dumps({"id": ident["api_image_id"], "revision": revision, "volumes": {},
                               "digests": ["image@" + ident["image_digest"]]})
        if argv[:2] == ["docker", "create"]:
            assert "--pull=never" in argv and "--read-only" in argv and "none" in argv
            assert "--cap-drop" in argv and "ALL" in argv and "--security-opt" in argv
            assert hosts.SYNTHETIC_NODE in hosts.SYNTHETIC_PROGRAM
            assert argv[-1] == hosts.SYNTHETIC_PROGRAM
            events.append("created")
            return "a" * 64
        if argv[:2] == ["docker", "rm"]:
            assert argv[-1] == "a" * 64
            events.append("removed")
            return ""
        raise AssertionError(argv[:2])

    def lease(argv, **kwargs):
        if argv[0] == sys.executable and "--resource" in argv:
            assert kwargs["cwd"] == root
            assert argv[argv.index("--resource") + 1] == "pytest-not-pg"
            manifest = json.loads(kwargs["input"])
            assert manifest["channel"] == "dev" and manifest["run"] == hosts.synthetic_run(run, "dev")
            proof = _synthetic_proof(ident, run, "dev")
            events.append("leased")
            return subprocess.CompletedProcess(argv, 0, "YGG_MODULE_PRODUCT=" + json.dumps(
                {k: proof[k] for k in ("result", "junit_sha256")}) + "\n", "")
        return original_run(argv, **kwargs)

    def state(identifier, name, image, source, *, ownership_only=False):
        assert identifier == "a" * 64 and image == ident["api_image_id"]
        return {"state": "exited", "exit": 0}

    monkeypatch.setattr(hosts, "command", docker)
    monkeypatch.setattr(hosts.subprocess, "run", lease)
    monkeypatch.setattr(acceptance, "isolated_container_state", state)
    proof = hosts.run_synthetic(candidate, root, ident, run, "dev")
    assert proof["result"]["receipt_retrieved"] and events == ["created", "leased", "removed"]
    assert "pytest.main" in hosts.SYNTHETIC_PROGRAM and "verify()\n" in hosts.SYNTHETIC_PROGRAM
    assert "projection_sha256" in proof["result"]
    # Run the actual bootstrap, source loader and Git materialization against
    # a synthetic installed owner, without connecting to a guest.
    monkeypatch.undo()
    _check_bootstrap(tmp_path / "boot")


def _check_bootstrap(directory):
    directory.mkdir()
    root = directory.resolve() / "installed"
    root.mkdir()
    _git(root, "init", "-q")
    files = {
        "Dockerfile": "synthetic Dockerfile\n", "docker-compose.yaml": "synthetic compose\n",
        "app/__init__.py": "", "app/ops/__init__.py": "",
        "app/ops/native_operations_acceptance_runner.py": """
import os
from pathlib import Path
class NativeChannel:
    def __init__(self, channel, operation): self.operation = operation
    def _native(self):
        root = Path(__file__).resolve().parents[2]
        return root, {"operation_id": self.operation}, {"revision": (root / "native-revision").read_text()}
""",
        "app/ops/postgres_deploy_linux.py": "class LinuxConfig: pass\n",
        "tests/__init__.py": "", "tests/operations/__init__.py": "",
        "tests/operations/module_boundary_hosts.py": """
from pathlib import Path
def host_endpoint(channel, operation, run, revision, stage, binding, root, snapshot):
    assert Path(__file__).resolve().is_relative_to(snapshot)
    assert root != snapshot
    print("synthetic verified candidate")
""",
    }
    for name, value in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    pinned = _commit(root, "installed")
    docker = _git(root, "rev-parse", "HEAD:Dockerfile")
    compose = _git(root, "rev-parse", "HEAD:docker-compose.yaml")
    (root / "candidate-marker").write_text("candidate")
    revision = _commit(root, "candidate")
    _git(root, "update-ref", "--no-deref", "HEAD", pinned)
    (root / "native-revision").write_text(revision)
    (root / "tests/operations/module_boundary_hosts.py").write_text("raise ValueError('installed must not execute')\n")
    config_dir = directory.resolve() / "config"
    config_dir.mkdir()
    config = config_dir / "test.json"
    config.write_text(json.dumps({"root": str(root)}))
    config.chmod(0o600)
    program = ('import socket; socket.gethostname = lambda: "ygg-test"\n' + transport.BOOTSTRAP
        .replace('Path("/etc/yggdrasil/bws-deploy")', f"Path({str(config_dir)!r})")
        .replace("info.st_uid != 0", "info.st_uid != os.getuid()")
        .replace("os.geteuid() != 0", "False")
        .replace(hosts.PINNED_ROOT, pinned)
        .replace("03a8ce561753633544608170732ba37e6fa5f1b7", pinned)
        .replace(hosts.LAUNCH["Dockerfile"][1], docker)
        .replace(hosts.LAUNCH["docker-compose.yaml"][1], compose))
    env = dict(os.environ)
    operation = str(uuid4())

    def execute():
        return subprocess.run([sys.executable, "-I", "-B", "-c", program, "test", operation,
            str(uuid4()), revision, "qualify", "none"], env=env, capture_output=True, text=True, timeout=60)

    accepted = execute()
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "synthetic verified candidate" in accepted.stdout
    (root / "Dockerfile").write_text("untrusted")
    assert execute().returncode != 0
