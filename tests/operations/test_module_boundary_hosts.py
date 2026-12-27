"""Contract tests for the per-host disposable acceptance route."""
from __future__ import annotations

import base64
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
from tests.operations import module_boundary_host_reader as reader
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
    paths = (*reader.PRODUCERS, "app/example.py", "mimer_runtime", "llm_contract", "companion-ui/companion-app",
             "schemas", "config", "configs", "vault", "docs/settings", "alembic.ini", "conftest.py", "pytest.ini",
             "pyproject.toml", "scripts/run_with_host_lease.py", "docker-compose.scalar-rollback.yml", "ops/scalar-rollback/nginx.conf",
             "docs/EPISODE_RESOLUTION_ENGINE/stream_registry.md", "tests/operations/module_boundary_acceptance.py",
             "mimer-mcp-sidecar/mimer_mcp_sidecar/__init__.py")
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("services:\n  api:\n    command: [python, $$TEST]\n" if name == "docker-compose.yaml"
                        else "installed " + name + "\n")
    pinned = _commit(root, "installed")
    launch = {name: (pinned, _git(root, "rev-parse", "HEAD:" + name)) for name in reader.LAUNCH}
    monkeypatch.setattr(reader, "PINNED_ROOT", pinned)
    monkeypatch.setattr(reader, "LAUNCH", launch)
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
            for name, (commit, blob) in reader.LAUNCH.items()}


def _synthetic_proof(ident, run, channel):
    selected = reader.synthetic_run(run, channel)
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

    def qualify(channel, operation, revision, root):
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
        assert hashlib.sha256(base64.b64decode(remote[-1])).hexdigest() == transport.READER_SHA256
        args = remote[7:-1]
        assert args[0] == channel
        calls.append((channel, args[4], args[2]))
        if failures.get("call") == (channel, args[4]):
            return subprocess.CompletedProcess(argv, 1)
        kwargs["stdout"].write(json.dumps(reader.serve(*args, tmp_path)).encode())
        return subprocess.CompletedProcess(argv, 0)

    def container(root, ident, run, channel, mode):
        assert root == tmp_path
        if mode == "isolate":
            assert calls[:2] == [("test", "qualify", calls[0][2]), ("dev", "qualify", calls[0][2])]
        return isolated if mode == "isolate" else _synthetic_proof(ident, run, channel)

    payload = (Path(reader.__file__).read_bytes())
    monkeypatch.setattr(transport, "reader_payload", lambda _: base64.b64encode(payload).decode())
    monkeypatch.setattr(reader, "qualify_host", qualify)
    monkeypatch.setattr(reader, "run_container", container)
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
    binding = reader.host_binding(identities["test"], _pg(identities["test"]), _launch())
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
    installed = reader.installed_launch(root)
    assert installed["Dockerfile"]["blob"] == reader.LAUNCH["Dockerfile"][1]
    (root / "docker-compose.yaml").write_text("drift")
    with pytest.raises(OperationsAcceptanceRefusal, match="host_launch_unqualified"):
        reader.installed_launch(root)
    (root / "docker-compose.yaml").write_text("services:\n  api:\n    command: [python, $$TEST]\n")
    (root / "Dockerfile").chmod(0o666)
    with pytest.raises(OperationsAcceptanceRefusal):
        reader.installed_launch(root)
    (root / "Dockerfile").chmod(0o644)
    (root / "Dockerfile").rename(root / "original")
    (root / "Dockerfile").symlink_to(root / "original")
    with pytest.raises(OperationsAcceptanceRefusal):
        reader.installed_launch(root)


def test_per_host_runner_contract(tmp_path, monkeypatch):
    root = _synthetic_root(tmp_path, monkeypatch)
    # A Git object returned under a false ID must not qualify its bytes.
    real_run = subprocess.run
    oid = _git(root, "rev-parse", "HEAD:Dockerfile")
    corrupt = b"x" * int(_git(root, "cat-file", "-s", oid))

    def corrupt_batch(argv, **kwargs):
        if "cat-file" in argv and "--batch" in argv:
            data = f"{oid} blob {len(corrupt)}\n".encode() + corrupt + b"\n"
            kwargs["stdout"].write(data)
            return subprocess.CompletedProcess(argv, 0)
        return real_run(argv, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", corrupt_batch)
        with pytest.raises(OperationsAcceptanceRefusal, match="host_producer_unqualified"):
            reader.git_blob_hashes(root, [oid])
    with monkeypatch.context() as patch:
        patch.setattr(reader, "MAX_GIT_BYTES", 1)
        with pytest.raises(OperationsAcceptanceRefusal, match="host_producer_unqualified"):
            reader.git_blob_hashes(root, [oid])
    candidate = tmp_path.resolve() / "candidate"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(root), str(candidate)], check=True)
    (candidate / "Dockerfile").write_text("candidate Dockerfile\n")
    (candidate / "docker-compose.yaml").write_text("candidate Compose\n")
    revision = _commit(candidate, "candidate")
    _git(root, "fetch", "-q", str(candidate), "HEAD")
    native = reader.HostChannel("test", str(uuid4()))
    sidecar_path = "mimer_mcp_sidecar/__init__.py"
    sidecar_hash = hashlib.sha256((root / "mimer-mcp-sidecar" / sidecar_path).read_bytes()).hexdigest()
    package = {"distribution": "mimer-mcp-sidecar", "sdk_version": "1.29.0", "files": {sidecar_path: sidecar_hash}}

    def installed_probe(argv):
        if argv[-1] == reader.PACKAGE_PROBE:
            return json.dumps(package)
        if argv[-1] == reader.BROWSER_PROBE:
            return json.dumps({"playwright": "fixture"})
        raise AssertionError()

    with monkeypatch.context() as patch:
        patch.setattr(reader, "command", installed_probe)
        assert native._package(root, revision)["files"] == package["files"]
        package["files"][sidecar_path] = "0" * 64
        with pytest.raises(OperationsAcceptanceRefusal, match="installed_sidecar_differs_from_candidate"):
            native._package(root, revision)
    _check_running_probe(native, monkeypatch)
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
    with pytest.raises(OperationsAcceptanceRefusal):
        native._qualified_running(root, revision, "unused", receipt)
    (root / reader.PRODUCERS[-1]).write_text("changed")
    with pytest.raises(OperationsAcceptanceRefusal, match="host_producer_unqualified"):
        native._resources(root, revision)
    (root / reader.PRODUCERS[-1]).write_text("installed " + reader.PRODUCERS[-1] + "\n")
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
            assert argv[argv.index("--user") + 1] == "65534:65534"
            assert argv[-1] == reader.CONTAINER_PROGRAM
            mount = argv[argv.index("--mount") + 1]
            source = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
            assert not (source / ".git").exists() and source.stat().st_mode & 0o005 == 0o005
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
            assert str(root / reader.LEASE_SCRIPT) in argv and "-I" in argv
            assert argv[argv.index("--resource") + 1] == "pytest-not-pg"
            manifest = json.loads(kwargs["input"])
            assert manifest["channel"] == "dev" and manifest["run"] == reader.synthetic_run(run, "dev")
            product = _synthetic_proof(ident, run, "dev")["result"]
            kwargs["stdout"].write(b"YGG_MODULE_RESULT=" + json.dumps({
                "product": product, "junit_sha256": "8" * 64,
                "cases": {"test_synthetic_product_journey": {"status": "passed", "seconds": 1.0}}}).encode() + b"\n")
            events.append("leased")
            return subprocess.CompletedProcess(argv, 0)
        return original_run(argv, **kwargs)

    def state(identifier, name, image, source, ownership_only=False):
        assert identifier == "a" * 64 and image == ident["api_image_id"]
        return {"state": "exited", "exit": 0}

    monkeypatch.setattr(reader, "command", docker)
    monkeypatch.setattr(reader.subprocess, "run", lease)
    monkeypatch.setattr(reader, "container_state", state)
    proof = reader.run_container(root, ident, run, "dev", "synthetic")
    assert proof["result"]["receipt_retrieved"] and events == ["created", "leased", "removed"]
    assert "pytest.main" in reader.CONTAINER_PROGRAM and "test_synthetic_product_journey" in reader.CONTAINER_PROGRAM
    assert "projection_sha256" in proof["result"]
    monkeypatch.undo()
    _check_bootstrap(tmp_path / "boot")


def _check_running_probe(native, monkeypatch):
    from app.ops import native_channel_probe

    revision, image = "a" * 40, "sha256:" + "b" * 64
    calls = []
    rows = {}
    for service, identifier in (("api", "c" * 64), ("companion-ui", "d" * 64)):
        rows[identifier] = {"Id": identifier, "Image": image, "State": {"Running": True}, "Mounts": [],
            "Config": {"Labels": {"org.opencontainers.image.revision": revision,
                "com.docker.compose.project": "pkm-test", "com.docker.compose.service": service},
                "Entrypoint": None, "Env": ["PKM_ENVIRONMENT=test", "VCS_REF=" + revision]}}

    def command(argv):
        calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return ("c" if argv[-1].endswith("=api") else "d") * 64
        if argv[:2] == ["docker", "inspect"]:
            return json.dumps([rows[argv[-1]]])
        if argv[:3] == ["docker", "image", "inspect"]:
            return json.dumps([{"RepoDigests": ["image@" + image]}])
        assert argv[:5] == ["docker", "exec", "--workdir", "/", "d" * 64]
        assert argv[5:10] == ["/usr/local/bin/python", "-I", "-S", "-B", "-c"]
        return '["172.20.0.2"]'

    with monkeypatch.context() as patch:
        patch.setattr(reader, "command", command)
        patch.setattr(native_channel_probe, "validate_native_gateway",
                      lambda values, api, ui, resolved: resolved == ["172.20.0.2"] or pytest.fail("DNS"))
        assert set(native._running(revision, image)) == {"api", "companion-ui"}
        assert any(argv[:2] == ["docker", "exec"] for argv in calls)
        rows["c" * 64]["Mounts"] = [{"Destination": "/app/app"}]
        with pytest.raises(OperationsAcceptanceRefusal):
            native._running(revision, image)


def _check_bootstrap(directory):
    directory.mkdir()
    root = directory.resolve() / "installed"
    root.mkdir()
    files = {
        "app/__init__.py": "", "app/ops/__init__.py": "",
        "app/ops/native_operations_acceptance_runner.py": 'MARKER = "installed native reader"\n',
        "tests/operations/module_boundary_hosts.py": 'raise ValueError("guest candidate executed")\n',
    }
    for name, value in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    config_dir = directory.resolve() / "config"
    config_dir.mkdir()
    config = config_dir / "test.json"
    config.write_text(json.dumps({"root": str(root)}))
    config.chmod(0o600)
    # The real bootstrap executes only the separately pinned operator reader.
    payload = (b'from app.ops.native_operations_acceptance_runner import MARKER\n'
               b'def serve(*args): return {"marker": MARKER}\n')
    pin = hashlib.sha256(payload).hexdigest()
    program = ('import socket; socket.gethostname = lambda: "ygg-test"\n' + transport.BOOTSTRAP
        .replace('Path("/etc/yggdrasil/bws-deploy")', f"Path({str(config_dir)!r})")
        .replace("info.st_uid != 0", "info.st_uid != os.getuid()")
        .replace("os.geteuid() != 0", "False")
        .replace(transport.READER_SHA256, pin))

    def execute(data):
        return subprocess.run([sys.executable, "-I", "-B", "-c", program, "test", str(uuid4()), str(uuid4()),
            "a" * 40, "qualify", "none", base64.b64encode(data).decode()], capture_output=True, text=True, timeout=30)

    accepted = execute(payload)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert json.loads(accepted.stdout) == {"marker": "installed native reader"}
    assert execute(payload + b"\nraise ValueError()\n").returncode != 0
    installed = root / "app/ops/native_operations_acceptance_runner.py"
    installed.chmod(0o666)
    assert execute(payload).returncode != 0
    installed.chmod(0o644)
    installed.rename(installed.with_suffix(".original"))
    installed.symlink_to(installed.with_suffix(".original"))
    assert execute(payload).returncode != 0
