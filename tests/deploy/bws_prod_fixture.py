"""Private temporary installer inputs and the actual signed promotion-test fixture."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import shutil
import time
from types import SimpleNamespace
import uuid

from app.ops import bws_installation_admission as admission
from app.ops import bws_installation_transaction as transaction
from app.ops import bws_installation_lifecycle as lifecycle
from app.ops import postgres_deploy_linux as linux
from app.release_channels import stable_promotion
from scripts import postgres_deploy_service as launcher
from tests.release_channels.test_stable_promotion_from_test import NOW, _git, synthetic_promotion


def _write(path, payload):
    path.write_text(json.dumps(payload))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prod_case(tmp_path, monkeypatch, *, prepare_candidate=None):
    def candidate(repo):
        script = repo / "scripts/postgres_deploy_service.py"
        script.parent.mkdir()
        script.write_bytes(Path(launcher.__file__).read_bytes())
        script.chmod(0o755)
        deployment = repo / "app/ops/postgres_deploy_linux.py"
        deployment.parent.mkdir()
        deployment.write_bytes(Path(linux.__file__).read_bytes())
        deployment.chmod(0o644)
        reader = repo / "app/ops/bws_installation_admission.py"
        reader.write_bytes(Path(admission.__file__).read_bytes())
        reader.chmod(0o644)
        if prepare_candidate is not None:
            prepare_candidate(repo)
        _git(repo, "add", "scripts", "app")

    release = synthetic_promotion(tmp_path, monkeypatch, prepare_candidate=candidate)
    release["execute"]()
    root = release["repo"]
    script = root / "scripts/postgres_deploy_service.py"
    plan = release["plan"]
    plan.chmod(0o600)
    runtime = tmp_path / "convergence"
    runtime.mkdir(mode=0o700)
    directory = tmp_path / "host"
    directory.mkdir(mode=0o700)
    (root / "config/deploy").mkdir(parents=True)
    installed = tmp_path / "installed"
    shutil.copytree(root, installed)
    deployment = installed / "app/ops/postgres_deploy_linux.py"
    deployment.write_bytes(deployment.read_bytes() + b"\n# installed generation\n")
    deployment.chmod(0o644)
    old = tmp_path / "launcher" / "yggdrasil-bws-deploy"
    old.parent.mkdir()
    old.write_bytes(script.read_bytes() + b"\n# installed generation\n")
    old.chmod(0o755)
    revision = release["sha"]
    request = {
        "action": "source-installation", "operation_id": str(uuid.uuid4()),
        "candidate_sha": revision, "image_digest": release["candidate"].digest, "bundle_name": "synthetic",
    }
    config = SimpleNamespace(channel="prod", root=installed, journal=SimpleNamespace(directory=runtime, channel="prod"))
    window = {"valid_from": int(time.time()) - 60, "valid_until": int(time.time()) + 600}
    qualification = {
        "schema": "bws-prod-source-qualification.v1", "channel": "prod", "operator": "Host operator",
        "procedure": "source-installation-and-recovery.v1", "host": "synthetic-host",
        "config_sha256": _write(directory / "prod.json", {"root": str(installed)}),
        "launcher_sha256": hashlib.sha256(old.read_bytes()).hexdigest(), "candidate_sha": revision, **window,
    }
    proof = directory / "prod.source-qualification.json"
    grant = directory / "prod.source-installation.json"
    approved = {
        "schema": "bws-prod-source-installation.v1", **request, "channel": "prod",
        "operator": "Installer operator", "promotion_plan": str(plan), **window,
        "qualification_sha256": _write(proof, qualification),
        "plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
        "release_operator": release["evidence"]["approval"]["operator"],
        "approved_plan_digest": release["evidence"]["approval"]["plan_digest"],
        "stable_sha": release["merged"], "functional_receipt_id": release["receipt"]["receipt_id"],
    }
    _write(grant, approved)
    # The signed fixture's clock and only the GitHub/host OS ports are synthetic.
    monkeypatch.setattr(stable_promotion, "datetime", SimpleNamespace(now=lambda tz: NOW))
    for module in (admission, transaction, launcher):
        monkeypatch.setattr(module, "_OWNER_UID", os.geteuid())
        monkeypatch.setattr(module, "_OWNER_GID", os.getegid())
    monkeypatch.setattr(launcher, "_RESERVATION_DIRECTORY", runtime)
    monkeypatch.setattr(launcher, "_open_owned_directory", lambda path: os.open(
        path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    ))
    monkeypatch.setattr(admission, "_RUNTIME_DIRECTORY", runtime)
    monkeypatch.setattr(admission, "_RECEIPT_DIRECTORY", runtime)
    monkeypatch.setattr(admission, "_HOST_CONFIGURATION", directory)
    monkeypatch.setattr(admission, "_FIXED_LAUNCHER", old)
    monkeypatch.setattr(lifecycle, "_public_launcher_bytes", old.read_bytes)
    monkeypatch.setattr(admission, "_open_directory", lambda path: (
        os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW), path.stat(),
    ))
    monkeypatch.setattr(linux.LinuxConfig, "load", lambda channel: config)
    binding, source = launcher._candidate_launcher_binding(root, revision)
    assert source == script.read_bytes()
    monkeypatch.setattr(sys, launcher._VERIFIED_CANDIDATE_ENTRYPOINT, binding, raising=False)
    monkeypatch.setattr(sys, "argv", [str(script), "rpc", "prod"])
    runtime_executable = tmp_path / "runtime"
    runtime_executable.write_bytes(b"synthetic executable")
    runtime_executable.chmod(0o755)
    monkeypatch.setattr(admission, "_FIXED_RUNTIME", runtime_executable)
    command = b"\0".join(os.fsencode(item) for item in (str(runtime_executable), *sys.argv)) + b"\0"

    def synthetic_stat(path, *args, **kwargs):
        return os.stat(runtime_executable if path == "/proc/self/exe" else path, *args, **kwargs)

    monkeypatch.setattr(admission, "os", SimpleNamespace(**{
        **vars(os), "stat": synthetic_stat, "uname": lambda: SimpleNamespace(nodename="synthetic-host"),
    }))
    process = tmp_path / "proc" / str(os.getpid())
    process.mkdir(parents=True)
    (process / "stat").write_text(f"{os.getpid()} (python) S " + "0 " * 18 + "345\n")
    (process / "status").write_text(f"Uid:\t{os.geteuid()}\t{os.geteuid()}\nGid:\t{os.getegid()}\t{os.getegid()}\n")
    (process / "cmdline").write_bytes(command)
    (process / "exe").symlink_to(runtime_executable)
    for module in (admission, launcher):
        monkeypatch.setattr(module, "_PROC", process.parent)
    monkeypatch.setattr(launcher, "_FIXED_RUNTIME", runtime_executable)

    def inspect(argv, **kwargs):
        assert argv[3:5] == ["image", "inspect"]
        return json.dumps([{"RepoDigests": [argv[-1]], "Config": {"Labels": {
            "org.opencontainers.image.revision": revision,
        }}}])

    monkeypatch.setattr(linux, "_command", inspect)
    return SimpleNamespace(
        request=request, config=config, root=root, script=script, runtime=runtime, old=old,
        approval=approved, qualification=qualification, proof=proof, grant=grant, release=release,
        plan=plan, save_approval=lambda: _write(grant, approved), owner=runtime / "prod.source-installation.lock",
        receipt=runtime / f"bws-source-installation-{request['operation_id']}.receipt.json",
    )
