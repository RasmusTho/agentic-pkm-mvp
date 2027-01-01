"""Real temporary files; no native admission, runtime, or dispatch is exercised."""
from __future__ import annotations

import ast
import builtins
from dataclasses import replace
import hashlib
import importlib
import json
import os
from pathlib import Path
import resource
import shutil
import socket
import stat
import subprocess

import pytest

from tests.deploy.bws_fixture_support import bws_secure_tmp_path  # noqa: F401


@pytest.fixture(autouse=True)
def denied_external_ports(monkeypatch):
    def denied(*_args, **_kwargs):
        pytest.fail("component reached a forbidden external process/network/Product port")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, denied)
    for name in ("system", "popen", "posix_spawn", "posix_spawnp", "fork", "forkpty", "execve", "_exit"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, denied)
    monkeypatch.setattr(resource, "setrlimit", denied)
    monkeypatch.setattr(socket, "socket", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    original_import = builtins.__import__

    def isolated_import(name, *args, **kwargs):
        if name.startswith("app.") and name not in {
            "app.ops", "app.ops.bws_control_installation",
            "app.ops.bws_installation_lifecycle",
        }:
            return denied()
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", isolated_import)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def case(tmp_path):
    module = importlib.import_module("app.ops.bws_control_installation")
    base = tmp_path.resolve()
    paths = {name: base / name for name in ("application", "control", "launcher", "backups")}
    for path in paths.values():
        path.mkdir(mode=0o755)
    legacy_contract = (Path(__file__).parent / "fixtures" / "host_secret_contract_legacy.json").read_bytes()
    specs = (
        ("launcher", "yggdrasil-bws-deploy", b"#!/fixed/python\nold launcher\n", 0o755, b"#!/fixed/python\nnew launcher\n"),
        ("application", "app/ops/helper.py", b"old source\x00\xff\n", 0o600, b"new source\n"),
        ("application", "app/ops/created.py", None, None, b"new module\n"),
        ("application", "app/ops/matching.py", b"unchanged\n", 0o644, b"unchanged\n"),
        ("application", "config/secrets/host_secret_contract.json", legacy_contract, 0o644, b'{"new":true}\n'),
        ("control", "app/ops/helper.py", b"control old\n", 0o644, b"control new\n"),
    )
    changes, payloads = [], {}
    for root, name, before, before_mode, after in specs:
        path = paths[root] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if before is not None:
            path.write_bytes(before)
            path.chmod(before_mode)
        changes.append(module.Change(root, name, None if before is None else digest(before),
                                     before_mode, digest(after), 0o755 if root == "launcher" else 0o644))
        payloads[(root, name)] = after

    def identity(path):
        info = path.stat()
        return module.Root(str(path), info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))

    roots = {key: identity(value) for key, value in paths.items() if key != "backups"}
    args = dict(roots=roots, changes=tuple(changes), payloads=payloads,
                backup_root=identity(paths["backups"]), bundle_name="synthetic-once")
    return module, paths, args


def snapshot(paths):
    return {str(path): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode), path.stat().st_ino)
            for key, root in paths.items() if key != "backups"
            for path in root.rglob("*") if path.is_file() and not path.is_symlink()}


def refused(module, args):
    with pytest.raises(module.InstallationRefused) as raised:
        module.install_public_files(**args)
    if raised.value.installation is not None:
        assert raised.value.installation.state == "refused"
        raised.value.installation.close()
    return raised.value


def _manifest_changes(module, count, payload=b"source\n"):
    changes, payloads = [], {}
    for index in range(count):
        path = f"app/ops/source_{index:04d}.py"
        key = ("application", path)
        changes.append(module.Change("application", path, None, None,
                                     digest(payload), 0o644))
        payloads[key] = payload
    return tuple(changes), payloads


def _root(module, path):
    info = path.stat()
    return module.Root(str(path), info.st_dev, info.st_ino, info.st_uid, info.st_gid,
                       stat.S_IMODE(info.st_mode))


@pytest.mark.parametrize("limits", [
    (64, -1), (64, None), (True, 8192), (0, 8192), (8192, 64), (64, False),
])
def test_source_descriptor_snapshot_rejects_unknown_or_invalid_hard_metadata(monkeypatch, limits):
    import resource
    module = importlib.import_module("app.ops.bws_control_installation")
    monkeypatch.setattr(resource, "getrlimit", lambda _which: limits)
    monkeypatch.setattr(os, "listdir", lambda _path: ["0", "1", "2"])
    assert module._source_descriptor_capacity_snapshot() is None
    with pytest.raises(module.InstallationRefused, match="descriptor_capacity_unknown"):
        module._source_descriptor_accounting()


@pytest.mark.parametrize("snapshot", [None, (0, 64), (True, 64, 8192), (-1, 64, 8192),
                                      (0, 64, None), (0, 128, 64)])
def test_source_descriptor_accounting_rejects_malformed_snapshot(monkeypatch, snapshot):
    module = importlib.import_module("app.ops.bws_control_installation")
    monkeypatch.setattr(module, "_source_descriptor_capacity_snapshot", lambda: snapshot)
    with pytest.raises(module.InstallationRefused, match="descriptor_capacity_unknown"):
        module._source_descriptor_accounting()


def test_source_manifest_budget_accepts_large_bounded_delta(secure_tmp_path, monkeypatch):
    module = importlib.import_module("app.ops.bws_control_installation")
    monkeypatch.setattr(module, "_source_descriptor_capacity_snapshot", lambda: (0, 1_000_000, 1_000_000))
    application = secure_tmp_path / "application"
    backups = secure_tmp_path / "backups"
    application.mkdir(mode=0o755)
    backups.mkdir(mode=0o755)
    (application / "app/ops").mkdir(mode=0o755, parents=True)
    (application / "app").chmod(0o755)
    (application / "app/ops").chmod(0o755)
    roots = {"application": _root(module, application)}
    backup_root = _root(module, backups)
    changes, payloads = _manifest_changes(module, 193)

    handle = module._prepare_full_source_files(
        roots=roots, changes=changes, payloads=payloads, backup_root=backup_root,
        bundle_name="large-source-delta",
    )
    try:
        assert handle.state == "prepared"
        assert len(handle._targets) == 193
        assert (backups / "large-source-delta" / "manifest.json").is_file()
    finally:
        handle.close()


def test_legacy_manifest_budget_cannot_opt_into_source_limit(secure_tmp_path):
    module = importlib.import_module("app.ops.bws_control_installation")
    application = secure_tmp_path / "application"
    backups = secure_tmp_path / "backups"
    application.mkdir(mode=0o755)
    backups.mkdir(mode=0o755)
    roots = {"application": _root(module, application)}
    backup_root = _root(module, backups)
    changes, payloads = _manifest_changes(module, 193)

    with pytest.raises(module.InstallationRefused, match="manifest_refused"):
        module.prepare_public_files(
            roots=roots, changes=changes, payloads=payloads, backup_root=backup_root,
            bundle_name="legacy-over-budget",
        )

    assert not list(backups.iterdir())


def test_source_manifest_budget_is_finite_and_bounds_payload_bytes(monkeypatch):
    module = importlib.import_module("app.ops.bws_control_installation")
    assert module._MAX_SOURCE_MANIFEST_CHANGES == 2 * module._MAX_SOURCE_FILES + 2

    roots = {"application": module.Root("/tmp/bws-source-app", 1, 2,
                                         os.geteuid(), os.getegid(), 0o755)}
    backup = module.Root("/tmp/bws-source-backup", 1, 3,
                         os.geteuid(), os.getegid(), 0o755)
    at_limit, at_limit_payloads = _manifest_changes(
        module, module._MAX_SOURCE_MANIFEST_CHANGES, b"x",
    )
    module._source_manifest(roots, at_limit, at_limit_payloads, backup)
    too_many, payloads = _manifest_changes(
        module, module._MAX_SOURCE_MANIFEST_CHANGES + 1, b"x",
    )
    with pytest.raises(module.InstallationRefused, match="manifest_refused"):
        module._source_manifest(roots, too_many, payloads, backup)

    monkeypatch.setattr(module, "_MAX_TOTAL_SOURCE_BYTES", 16)
    at_byte_limit, at_byte_limit_payloads = _manifest_changes(module, 2, b"12345678")
    module._source_manifest(roots, at_byte_limit, at_byte_limit_payloads, backup)
    over_limit, over_limit_payloads = _manifest_changes(module, 3, b"12345678")
    with pytest.raises(module.InstallationRefused, match="manifest_refused"):
        module._source_manifest(roots, over_limit, over_limit_payloads, backup)


def test_source_descriptor_budget_covers_apply_and_compensation(secure_tmp_path, monkeypatch):
    module = importlib.import_module("app.ops.bws_control_installation")
    application = secure_tmp_path / "application"
    launcher = secure_tmp_path / "launcher"
    backups = secure_tmp_path / "backups"
    for directory in (application, launcher, backups):
        directory.mkdir(mode=0o755)
    app_ops = application / "app/ops"
    contract_directory = application / "config/secrets"
    app_ops.mkdir(mode=0o755, parents=True)
    contract_directory.mkdir(mode=0o755, parents=True)
    app_root = _root(module, application)
    launcher_root = _root(module, launcher)
    backup_root = _root(module, backups)
    roots = {"application": app_root, "launcher": launcher_root}

    changes, payloads, before_state = [], {}, {}

    def add(root_name, path, before, after, mode):
        target_root = roots[root_name]
        target = Path(target_root.path) / path
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        if before is not None:
            target.write_bytes(before)
            target.chmod(mode)
        key = (root_name, path)
        changes.append(module.Change(
            root_name, path, None if before is None else digest(before),
            None if before is None else mode, digest(after), mode,
        ))
        payloads[key] = after
        before_state[key] = (before, mode if before is not None else None)

    fixed_after_bytes = sum(len(raw) for raw in (
        b"NEW_DEPLOYMENT = True\n", b"NEW_ADMISSION = True\n",
        b'{"schema": 2}\n', b"#!/bin/sh\nNEW=1\n",
    ))
    generated_total_bytes = 8_102_989 - fixed_after_bytes
    base_size, extra_bytes = divmod(generated_total_bytes, 225)
    for index in range(225):
        variant = index % 8
        target_size = base_size + (index < extra_bytes)
        after_prefix = f"NEW_SOURCE = {variant}\n".encode()
        after = after_prefix + b"#" * (target_size - len(after_prefix))
        if index < 165:
            before_prefix = f"OLD_SOURCE = {variant}\n".encode()
            before = before_prefix + b"!" * (target_size - len(before_prefix))
        else:
            before = None
        add("application", f"app/ops/generated_budget_{index:04d}.py",
            before, after, 0o644)
    add("application", "app/ops/postgres_deploy_linux.py",
        b"OLD_DEPLOYMENT = True\n", b"NEW_DEPLOYMENT = True\n", 0o644)
    add("application", "app/ops/bws_installation_admission.py",
        b"OLD_ADMISSION = True\n", b"NEW_ADMISSION = True\n", 0o644)
    add("application", "config/secrets/host_secret_contract.json",
        b'{"schema": 1}\n', b'{"schema": 2}\n', 0o644)
    add("launcher", "yggdrasil-bws-deploy",
        b"#!/bin/sh\nOLD=1\n", b"#!/bin/sh\nNEW=1\n", 0o755)
    changes = tuple(changes)
    assert len(changes) == 229
    assert sum(change.before_sha256 is not None for change in changes) == 169
    assert sum(len(payload) for payload in payloads.values()) == 8_102_989

    required = module._source_descriptor_peak(roots, changes, backup_root)
    monkeypatch.setattr(module, "_source_descriptor_capacity_snapshot", lambda: (0, required, required))

    original_open, original_close = os.open, os.close
    open_descriptors = set()
    peak_open_descriptors = 0

    def tracked_open(*args, **kwargs):
        nonlocal peak_open_descriptors
        descriptor = original_open(*args, **kwargs)
        open_descriptors.add(descriptor)
        peak_open_descriptors = max(peak_open_descriptors, len(open_descriptors))
        if len(open_descriptors) > required:
            open_descriptors.remove(descriptor)
            original_close(descriptor)
            raise OSError("synthetic descriptor capacity exceeded")
        return descriptor

    def tracked_close(descriptor):
        open_descriptors.discard(descriptor)
        return original_close(descriptor)

    with monkeypatch.context() as descriptor_ports:
        descriptor_ports.setattr(os, "open", tracked_open)
        descriptor_ports.setattr(os, "close", tracked_close)
        handle = module._prepare_full_source_files(
            roots=roots, changes=changes, payloads=payloads, backup_root=backup_root,
            bundle_name="source-descriptor-budget",
        )
        try:
            assert handle.state == "prepared"
            assert len(handle._targets) == 229
            backup_sizes = {saved.fd: len(saved.data) for saved in handle._backup_files.values()}
            backup_descriptors = set(backup_sizes)
            backup_read_count = 0
            backup_read_bytes = 0
            original_read = module._read

            def counted_read(descriptor):
                nonlocal backup_read_count, backup_read_bytes
                data = original_read(descriptor)
                if descriptor in backup_descriptors:
                    backup_read_count += 1
                    backup_read_bytes += len(data)
                return data

            descriptor_ports.setattr(module, "_read", counted_read)
            assert module.apply_public_files(handle) is handle
            assert handle.state == "installed"
            for change in changes:
                path = Path(roots[change.root].path) / change.path
                assert path.read_bytes() == payloads[(change.root, change.path)]
                assert stat.S_IMODE(path.stat().st_mode) == change.mode

            outcomes = module.compensate_public_files(handle)
            assert len(outcomes) == 229
            assert handle.compensation_complete is True
            assert all(outcome != "refused" for _path, outcome in outcomes)
            for change in changes:
                path = Path(roots[change.root].path) / change.path
                before, before_mode = before_state[(change.root, change.path)]
                if before is None:
                    assert not path.exists()
                else:
                    assert path.read_bytes() == before
                    assert stat.S_IMODE(path.stat().st_mode) == before_mode
            # From instrumented apply entry through compensation, whole-bundle
            # checks run at apply entry/each target/apply exit and compensation
            # entry/each target. The prepare-time check predates instrumentation.
            complete_bundle_checks = 3 + 2 * len(changes)
            expected_reads = complete_bundle_checks * len(backup_descriptors)
            expected_read_bytes = complete_bundle_checks * sum(
                backup_sizes.values()
            )
            assert backup_read_count == expected_reads
            assert backup_read_bytes == expected_read_bytes
            assert backup_read_count == 78_370
            assert backup_read_bytes == 2_765_700_811
        finally:
            handle.close()
    assert peak_open_descriptors <= required
    assert not open_descriptors
    assert handle.state == "closed"
    assert (backups / "source-descriptor-budget" / "manifest.json").is_file()


@pytest.mark.parametrize(("root", "path", "mode", "existing", "accepted"), [
    ("application", "docker-compose.yaml", 0o644, True, True),
    ("application", "scripts/deploy_channel.sh", 0o755, True, True),
    ("application", "docker-compose.yaml", 0o644, False, False),
    ("application", "docker-compose.yaml", 0o755, True, False),
    ("application", "scripts/deploy_channel.sh", 0o644, True, False),
    ("application", "docker-compose.prod.yml", 0o644, True, False),
    ("application", "scripts/other.sh", 0o755, True, False),
    ("control", "docker-compose.yaml", 0o644, True, False),
])
def test_manifest_admits_only_fixed_deploy_tooling(case, root, path, mode, existing, accepted):
    module, _paths, args = case
    data = b"tooling\n"
    digest = hashlib.sha256(data).hexdigest()
    change = module.Change(root, path, digest if existing else None, mode if existing else None,
                           digest, mode)
    roots, backup = {root: args["roots"][root]}, args["backup_root"]
    if accepted:
        module._source_manifest(roots, (change,), {(root, path): data}, backup)
    else:
        with pytest.raises(module.InstallationRefused):
            module._source_manifest(roots, (change,), {(root, path): data}, backup)


@pytest.mark.parametrize("path", [
    "scripts/lib/deploy_channel_compose.sh",
    "scripts/lib/instance_state_deployment.sh",
])
def test_channel_reader_library_installation_boundary(case, path):
    module, _paths, args = case
    data = b"# synthetic reader\n"
    old_hash = digest(b"# previous reader\n")
    for root, target, mode, before in (
        ("application", path, 0o644, old_hash),
        ("application", path, 0o755, old_hash),
        ("application", path, 0o600, old_hash),
        ("application", path, 0o644, None),
        ("control", path, 0o644, old_hash),
        ("application", "scripts/lib/unrelated_reader.sh", 0o644, old_hash),
        ("application", "scripts/lib/../lib/deploy_channel_compose.sh", 0o644, old_hash),
    ):
        change = module.Change(root, target, before, 0o644 if before else None, digest(data), mode)
        roots = {root: args["roots"][root]}
        payloads = {(root, target): data}
        if (root, target, mode, before) == ("application", path, 0o644, old_hash):
            module._source_manifest(roots, (change,), payloads, args["backup_root"])
        else:
            with pytest.raises(module.InstallationRefused):
                module._source_manifest(roots, (change,), payloads, args["backup_root"])


@pytest.mark.parametrize("fault", [
    "traversal", "absolute", "double_slash", "backslash", "extra_payload", "duplicate", "wrong_kind",
    "control_json", "control_scripts", "other_launcher", "bad_hash", "hash_mismatch", "bad_before", "bad_mode", "absence_mode",
    "symlink", "ancestor_symlink", "root_symlink", "hardlink", "mode_drift", "root_owner", "root_identity",
    "unsafe_directory", "unsafe_root", "alias_root", "missing_before",
])
def test_public_manifest_and_target_boundaries(case, fault):
    module, paths, args = case
    change = args["changes"][1]
    path = paths["application"] / change.path
    edit = {}
    if fault in {"traversal", "absolute", "double_slash", "backslash", "wrong_kind"}:
        edit["path"] = {"traversal": "app/../outside.py", "absolute": "/app/a.py",
                        "double_slash": "app//a.py", "backslash": "app/ops\\a.py", "wrong_kind": "config/private.json"}[fault]
    elif fault == "extra_payload":
        args["payloads"][("application", "app/extra.py")] = b"extra"
    elif fault == "duplicate":
        args["changes"] += (change,)
    elif fault == "control_json":
        edit.update(root="control", path="config/secrets/host_secret_contract.json")
    elif fault == "control_scripts":
        edit.update(root="control", path="scripts/helper.py")
    elif fault == "other_launcher":
        edit.update(root="launcher", path="other-launcher")
    elif fault == "bad_hash":
        edit["after_sha256"] = "A" * 64
    elif fault == "hash_mismatch":
        edit["after_sha256"] = "0" * 64
    elif fault == "bad_before":
        edit["before_sha256"] = "bad"
    elif fault == "bad_mode":
        edit["mode"] = 0o700
    elif fault == "absence_mode":
        edit["before_sha256"] = None
    elif fault == "symlink":
        path.rename(path.with_suffix(".held"))
        path.symlink_to(path.with_suffix(".held"))
    elif fault == "ancestor_symlink":
        parent = path.parent
        parent.rename(parent.with_name("held"))
        parent.symlink_to(parent.with_name("held"), target_is_directory=True)
    elif fault == "root_symlink":
        root = paths["application"]
        root.rename(root.with_name("held-root"))
        root.symlink_to(root.with_name("held-root"), target_is_directory=True)
    elif fault == "hardlink":
        os.link(path, path.with_suffix(".linked"))
    elif fault == "mode_drift":
        path.chmod(0o666)
    elif fault == "root_owner":
        args["roots"]["application"] = replace(args["roots"]["application"], uid=os.getuid() + 1)
    elif fault == "root_identity":
        args["roots"]["application"] = replace(args["roots"]["application"], inode=0)
    elif fault == "unsafe_directory":
        path.parent.chmod(0o777)
    elif fault == "unsafe_root":
        paths["application"].chmod(0o777)
    elif fault == "alias_root":
        args["roots"]["control"] = args["roots"]["application"]
    elif fault == "missing_before":
        path.unlink()
    if edit:
        changed = replace(change, **edit)
        args["changes"] = (args["changes"][0], changed, *args["changes"][2:])
        if (changed.root, changed.path) != (change.root, change.path):
            args["payloads"][(changed.root, changed.path)] = args["payloads"].pop((change.root, change.path))
    before = snapshot(paths)
    refused(module, args)
    assert snapshot(paths) == before
    assert not list(paths["backups"].iterdir())


@pytest.mark.parametrize("fault", ["file_fsync", "bundle_fsync", "parent_fsync", "partial_write", "foreign_same_bytes", "swapped_publication"])
def test_backup_publication_preserves_exact_ownership(case, monkeypatch, fault):
    module, paths, args = case
    before = snapshot(paths)
    original_fsync, original_write = os.fsync, os.write
    backup_parent = paths["backups"].stat().st_ino
    failed = False

    def fsync(fd):
        nonlocal failed
        info = os.fstat(fd)
        match = ((fault == "file_fsync" and stat.S_ISREG(info.st_mode))
                 or (fault == "bundle_fsync" and stat.S_ISDIR(info.st_mode) and info.st_ino != backup_parent)
                 or (fault == "parent_fsync" and info.st_ino == backup_parent))
        if match and not failed:
            failed = True
            raise OSError("injected fsync failure")
        original_fsync(fd)
        if fault == "swapped_publication" and info.st_ino == backup_parent and not failed:
            failed = True
            bundle = paths["backups"] / args["bundle_name"]
            bundle.rename(bundle.with_name("retained-owned"))
            shutil.copytree(bundle.with_name("retained-owned"), bundle)

    calls = 0

    def write(fd, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_write(fd, data[:3])
        raise OSError("partial owned backup")

    if fault == "foreign_same_bytes":
        with module.install_public_files(**args) as first:
            assert module.compensate_public_files(first)
        bundle = paths["backups"] / args["bundle_name"]
        bundle.rename(bundle.with_name("historical"))
        shutil.copytree(bundle.with_name("historical"), bundle)
        original = bundle.stat().st_ino
        before = snapshot(paths)
    elif fault == "partial_write":
        monkeypatch.setattr(os, "write", write)
    else:
        monkeypatch.setattr(os, "fsync", fsync)
    error = refused(module, args)
    assert snapshot(paths) == before
    bundle = paths["backups"] / args["bundle_name"]
    assert bundle.is_dir()  # Incomplete owned backups are retained, never re-used.
    if fault == "foreign_same_bytes":
        assert error.reason == "bundle_exists" and bundle.stat().st_ino == original
    else:
        assert error.installation._bundle is not None
    assert error.installation.compensation == []
    refused(module, args)


def test_public_files_and_launcher_install_exactly(case, monkeypatch):
    module, paths, args = case
    matching = paths["application"] / "app/ops/matching.py"
    untouched = matching.stat()
    original_write = os.write
    # Short writes are completed, not mistaken for a complete backup or target.
    monkeypatch.setattr(os, "write", lambda fd, raw: original_write(fd, raw[:max(1, len(raw) // 2)]))
    with module.install_public_files(**args) as handle:
        assert handle.state == "installed"
        for change in args["changes"]:
            path = paths[change.root] / change.path
            assert path.read_bytes() == args["payloads"][(change.root, change.path)]
            assert stat.S_IMODE(path.stat().st_mode) == change.mode
        assert matching.stat().st_ino == untouched.st_ino
        assert matching.stat().st_mtime_ns == untouched.st_mtime_ns
        bundle = Path(handle.bundle_path)
        rows = json.loads((bundle / "manifest.json").read_bytes())
        assert rows[2]["before"] is None
        assert rows[0]["before"]["mode"] == 0o755
        assert rows[1]["before"]["mode"] == 0o600
        assert (bundle / "0001.before").read_bytes() == b"old source\x00\xff\n"
        assert {stat.S_IMODE(p.stat().st_mode) for p in bundle.iterdir()} == {0o600}
    assert bundle.exists()


def test_prepare_publishes_backup_without_replacing_targets(case):
    module, paths, args = case
    before = snapshot(paths)

    handle = module.prepare_public_files(**args)

    assert handle.state == "prepared"
    assert snapshot(paths) == before
    bundle = Path(handle.bundle_path)
    assert bundle.is_dir()
    assert json.loads((bundle / "manifest.json").read_bytes())
    assert not (paths["application"] / "app/ops/created.py").exists()
    assert (paths["launcher"] / "yggdrasil-bws-deploy").read_bytes() == b"#!/fixed/python\nold launcher\n"

    assert module.apply_public_files(handle) is handle
    assert handle.state == "installed"
    assert all(outcome != "refused" for _, outcome in module.compensate_public_files(handle))
    assert handle.compensation_attempted is True
    assert handle.compensation_complete is True
    handle.close()


def test_prepared_handle_proves_no_change_before_restored_old_start(case):
    module, paths, args = case
    before = snapshot(paths)
    handle = module.prepare_public_files(**args)

    assert module.compensate_public_files(handle) == ()
    assert handle.compensation_attempted is True
    assert handle.compensation_complete is True
    assert handle.state == "compensated"
    assert snapshot(paths) == before
    assert Path(handle.bundle_path).is_dir()
    handle.close()


def test_prepared_compensation_refuses_drift_in_an_already_matching_target(case):
    module, paths, args = case
    handle = module.prepare_public_files(**args)
    matching = paths["application"] / "app/ops/matching.py"
    matching.write_bytes(b"foreign after preflight\n")
    matching.chmod(0o644)
    foreign_inode = matching.stat().st_ino

    with pytest.raises(module.InstallationRefused, match="compensation_refused"):
        module.compensate_public_files(handle)

    assert handle.compensation_attempted is True
    assert handle.compensation_complete is False
    assert dict(handle.compensation)["app/ops/matching.py"] == "refused"
    assert matching.stat().st_ino == foreign_inode
    assert matching.read_bytes() == b"foreign after preflight\n"
    handle.close()


def test_apply_refuses_drift_after_preparation_without_overwriting_it(case):
    module, paths, args = case
    handle = module.prepare_public_files(**args)
    changed = paths["application"] / "app/ops/helper.py"
    changed.write_bytes(b"foreign after backup\n")
    changed.chmod(0o600)
    foreign_inode = changed.stat().st_ino

    with pytest.raises(module.InstallationRefused, match="file_drift") as raised:
        module.apply_public_files(handle)

    assert raised.value.installation is handle
    assert handle.state == "refused"
    assert changed.stat().st_ino == foreign_inode
    assert changed.read_bytes() == b"foreign after backup\n"
    assert (paths["launcher"] / "yggdrasil-bws-deploy").read_bytes() == b"#!/fixed/python\nold launcher\n"
    assert Path(handle.bundle_path).is_dir()
    handle.close()


def test_apply_refuses_a_closed_or_consumed_handle(case):
    module, _paths, args = case
    handle = module.prepare_public_files(**args)
    handle.close()
    with pytest.raises(module.InstallationRefused, match="installation_state_refused"):
        module.apply_public_files(handle)


def test_handle_refuses_apply_and_close_from_a_different_process(case):
    module, paths, args = case
    before = snapshot(paths)
    handle = module.prepare_public_files(**args)
    owner_pid = handle._owner_pid
    handle._owner_pid = owner_pid + 1

    with pytest.raises(module.InstallationRefused, match="installation_owner_process_refused"):
        module.apply_public_files(handle)
    with pytest.raises(module.InstallationRefused, match="installation_owner_process_refused"):
        handle.close()

    assert handle.state == "prepared"
    assert snapshot(paths) == before
    handle._owner_pid = owner_pid
    handle.close()


def test_prepared_state_cannot_be_reconstructed_from_a_path(case):
    module, paths, args = case
    before = snapshot(paths)
    foreign = module.Installation(args["backup_root"].path + "/synthetic", state="prepared")

    with pytest.raises(module.InstallationRefused, match="installation_state_refused"):
        module.apply_public_files(foreign)

    assert snapshot(paths) == before
    assert not list(paths["backups"].iterdir())


@pytest.mark.parametrize("fault", ["mid_install", "rename_then_error", "link_then_error", "target_fsync", "target_partial_write", "foreign_same_bytes", "inplace_drift", "newcomer"])
def test_partial_install_compensation_is_exact_and_owned(case, monkeypatch, fault):
    module, paths, args = case
    before = snapshot(paths)
    historical = paths["backups"] / "historical"
    historical.mkdir()
    (historical / "pin").write_bytes(b"retain forever")
    original_replace, original_link, original_fsync, original_write = os.replace, os.link, os.fsync, os.write
    calls = 0
    created = paths["application"] / "app/ops/created.py"
    launcher = paths["launcher"] / "yggdrasil-bws-deploy"
    foreign_inode = None

    def replace_file(src, dst, **kwargs):
        nonlocal calls, foreign_inode
        calls += 1
        if fault == "rename_then_error" and calls == 3:
            assert dst == "host_secret_contract.json"
            original_replace(src, dst, **kwargs)
            raise OSError("rename completed but acknowledgement failed")
        if calls == 3 and fault in {"mid_install", "foreign_same_bytes", "inplace_drift"}:
            if fault == "foreign_same_bytes":
                foreign = launcher.with_name("foreign")
                foreign.write_bytes(launcher.read_bytes())
                foreign.chmod(0o755)
                original_replace(foreign, launcher)
                foreign_inode = launcher.stat().st_ino
            elif fault == "inplace_drift":
                launcher.write_bytes(b"foreign bytes")
                foreign_inode = launcher.stat().st_ino
            raise OSError("mid-install failure")
        return original_replace(src, dst, **kwargs)

    def link(src, dst, **kwargs):
        if fault == "newcomer":
            created.write_bytes(b"foreign newcomer")
            created.chmod(0o644)
        result = original_link(src, dst, **kwargs)
        if fault == "link_then_error":
            raise OSError("link completed but acknowledgement failed")
        return result

    def write(fd, raw):
        if fault == "target_partial_write" and raw == b"new source\n":
            original_write(fd, raw[:2])
            raise OSError("partial staged target")
        return original_write(fd, raw)

    failed = False

    def fsync(fd):
        nonlocal failed
        if fault == "target_fsync" and os.fstat(fd).st_ino == paths["launcher"].stat().st_ino and not failed:
            failed = True
            raise OSError("target directory durability unknown")
        return original_fsync(fd)

    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "write", write)
    error = refused(module, args)
    result = dict(error.installation.compensation)
    assert error.installation.compensation_attempted is True
    assert error.installation.compensation_complete is all(
        outcome != "refused" for outcome in result.values()
    )
    assert (historical / "pin").read_bytes() == b"retain forever"
    assert (paths["backups"] / args["bundle_name"] / "manifest.json").is_file()
    if fault in {"foreign_same_bytes", "inplace_drift"}:
        assert launcher.stat().st_ino == foreign_inode
        assert result["yggdrasil-bws-deploy"] == "refused"
        before.pop(str(launcher))
    if fault == "newcomer":
        assert created.read_bytes() == b"foreign newcomer"
    else:
        assert not created.exists()
    for name, (data, mode, _) in before.items():
        assert Path(name).read_bytes() == data
        assert stat.S_IMODE(Path(name).stat().st_mode) == mode
    if fault not in {"foreign_same_bytes", "inplace_drift"}:
        assert result["yggdrasil-bws-deploy"] == "restored"


@pytest.mark.parametrize("fault", ["missing", "malformed", "foreign_file", "foreign_bundle", "partial", "ancestor", "closed", "replay"])
def test_uncertain_or_foreign_recovery_refuses(case, fault):
    module, paths, args = case
    handle = module.install_public_files(**args)
    bundle = Path(handle.bundle_path)
    saved = bundle / "0000.before"
    if fault == "missing":
        saved.unlink()
    elif fault == "malformed":
        (bundle / "manifest.json").write_bytes(b"{}")
    elif fault == "foreign_file":
        raw = saved.read_bytes()
        saved.unlink()
        saved.write_bytes(raw)
        saved.chmod(0o600)
    elif fault == "foreign_bundle":
        bundle.rename(bundle.with_name("retained-owned"))
        shutil.copytree(bundle.with_name("retained-owned"), bundle)
    elif fault == "partial":
        saved.write_bytes(b"partial")
    elif fault == "ancestor":
        root = paths["control"]
        root.rename(root.with_name("retained-control"))
        shutil.copytree(root.with_name("retained-control"), root)
    elif fault == "closed":
        handle.close()
    elif fault == "replay":
        assert module.compensate_public_files(handle)
    before = snapshot(paths)
    if fault in {"closed", "replay"}:
        with pytest.raises(module.InstallationRefused, match="compensation_state_refused"):
            module.compensate_public_files(handle)
    else:
        with pytest.raises(module.InstallationRefused, match="compensation_refused"):
            module.compensate_public_files(handle)
        outcomes = handle.compensation
        assert outcomes and all(outcome == "refused" for _, outcome in outcomes)
        assert handle.state == "compensation_refused"
    assert snapshot(paths) == before
    assert bundle.exists()
    handle.close()


def test_component_has_no_native_execution_entrypoint(case):
    module, paths, args = case
    # Re-import executes the module with the denied process/socket/Product ports.
    module = importlib.reload(module)
    # Reload produces new dataclass types; build the public typed inputs from
    # those imported definitions rather than retaining pre-reload instances.
    args["changes"] = tuple(module.Change(**vars(change)) for change in args["changes"])
    args["roots"] = {name: module.Root(**vars(root)) for name, root in args["roots"].items()}
    args["backup_root"] = module.Root(**vars(args["backup_root"]))
    assert not hasattr(module, "main") and not hasattr(module, "run")
    tree = ast.parse(Path(module.__file__).read_text())
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imports |= {name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names}
    assert imports <= {
        "__future__", "fcntl", "hashlib", "json", "os", "pathlib", "re", "resource",
        "stat", "dataclasses", "typing", "uuid", "weakref", "sys", "threading",
        "app.ops.bws_installation_lifecycle",
    }
    with module.install_public_files(**args) as handle:
        assert handle.state == "installed"
        assert all(outcome != "refused" for _, outcome in module.compensate_public_files(handle))
    assert not (paths["application"] / "app/ops/created.py").exists()


def test_component_calls_are_serialized_without_native_admission(case):
    module, paths, args = case
    with module.install_public_files(**args) as first:
        installed = snapshot(paths)
        refused(module, {**args, "bundle_name": "second-invocation"})
        assert snapshot(paths) == installed
        assert not (paths["backups"] / "second-invocation").exists()
        assert all(outcome != "refused" for _, outcome in module.compensate_public_files(first))


def test_install_refuses_same_byte_target_replacement_after_backup(case, monkeypatch):
    module, paths, args = case
    launcher = paths["launcher"] / "yggdrasil-bws-deploy"
    original_fsync = os.fsync
    replaced = False
    foreign_inode = None

    def fsync(fd):
        nonlocal replaced, foreign_inode
        original_fsync(fd)
        if os.fstat(fd).st_ino == paths["backups"].stat().st_ino and not replaced:
            replaced = True
            foreign = launcher.with_name("foreign")
            foreign.write_bytes(launcher.read_bytes())
            foreign.chmod(0o755)
            os.replace(foreign, launcher)
            foreign_inode = launcher.stat().st_ino

    monkeypatch.setattr(os, "fsync", fsync)
    error = refused(module, args)
    assert error.reason == "file_drift"
    assert error.installation.compensation == []
    assert launcher.stat().st_ino == foreign_inode
    assert launcher.read_bytes() == b"#!/fixed/python\nold launcher\n"


@pytest.mark.parametrize("backup_name", ["0000.before", "0001.before", "manifest.json"])
def test_mid_phase_backup_corruption_stops_before_the_next_target_effect(case, monkeypatch, backup_name):
    module, paths, args = case
    handle = module.prepare_public_files(**args)
    launcher = paths["launcher"] / "yggdrasil-bws-deploy"
    next_target = paths["application"] / "app/ops/helper.py"
    corrupted_backup = Path(handle.bundle_path) / backup_name
    original_replace = module._replace
    corrupted = False

    def replace_then_corrupt(handle_arg, target, data, mode, expected):
        nonlocal corrupted
        result = original_replace(handle_arg, target, data, mode, expected)
        if target.change.path == "yggdrasil-bws-deploy" and not corrupted:
            corrupted_backup.write_bytes(b"tampered backup bytes\n")
            corrupted = True
        return result

    monkeypatch.setattr(module, "_replace", replace_then_corrupt)
    with pytest.raises(module.InstallationRefused, match="file_drift") as raised:
        module.apply_public_files(handle)

    assert corrupted is True
    assert launcher.read_bytes() == args["payloads"][("launcher", "yggdrasil-bws-deploy")]
    assert next_target.read_bytes() == b"old source\x00\xff\n"
    assert raised.value.installation is handle
    assert handle.compensation_complete is False
    assert corrupted_backup.read_bytes() == b"tampered backup bytes\n"
    handle.close()


def test_compensation_never_removes_foreign_same_byte_new_target(case):
    module, paths, args = case
    with module.install_public_files(**args) as handle:
        created = paths["application"] / "app/ops/created.py"
        foreign = created.with_name("foreign")
        foreign.write_bytes(created.read_bytes())
        foreign.chmod(0o644)
        os.replace(foreign, created)
        foreign_inode = created.stat().st_ino
        with pytest.raises(module.InstallationRefused, match="compensation_refused"):
            module.compensate_public_files(handle)
        outcomes = dict(handle.compensation)
        assert outcomes["app/ops/created.py"] == "refused"
        assert created.stat().st_ino == foreign_inode
        assert created.read_bytes() == b"new module\n"
        assert outcomes["yggdrasil-bws-deploy"] == "restored"


@pytest.mark.parametrize("field,value", [
    ("mode", float(0o644)), ("mode", True), ("mode", "0644"),
    ("before_mode", float(0o600)), ("before_mode", False), ("before_mode", "0600"),
])
def test_mode_types_refuse_before_any_backup_or_target_write(case, field, value):
    module, paths, args = case
    # This is the second target: the old implementation installed the launcher
    # before float(0644) reached fchmod and escaped its compensation exception path.
    bad = replace(args["changes"][1], **{field: value})
    args["changes"] = (args["changes"][0], bad, *args["changes"][2:])
    before = snapshot(paths)
    refused(module, args)
    assert snapshot(paths) == before
    assert not list(paths["backups"].iterdir())


@pytest.mark.parametrize("field", ["device", "inode", "uid", "gid", "mode"])
def test_root_identity_types_refuse_before_backup(case, field):
    module, paths, args = case
    root = args["roots"]["application"]
    args["roots"]["application"] = replace(root, **{field: float(getattr(root, field))})
    before = snapshot(paths)
    assert refused(module, args).reason == "root_refused"
    assert snapshot(paths) == before
    assert not list(paths["backups"].iterdir())


@pytest.mark.parametrize("fault", ["valid", "missing_manifest", "missing_saved", "malformed", "foreign_manifest", "foreign_bundle", "extra_file"])
def test_all_matching_invalid_backup_is_transaction_refusal(case, fault):
    module, paths, args = case
    changes, payloads = [], {}
    for change in args["changes"]:
        if change.before_sha256 is None:
            continue
        path = paths[change.root] / change.path
        path.chmod(change.mode)
        raw = path.read_bytes()
        changes.append(replace(change, before_mode=change.mode, after_sha256=digest(raw)))
        payloads[(change.root, change.path)] = raw
    args.update(changes=tuple(changes), payloads=payloads)
    before = snapshot(paths)
    with module.install_public_files(**args) as handle:
        assert all(target.written is None for target in handle._targets)
        bundle = Path(handle.bundle_path)
        manifest = bundle / "manifest.json"
        if fault == "missing_manifest":
            manifest.unlink()
        elif fault == "missing_saved":
            (bundle / "0000.before").unlink()
        elif fault == "malformed":
            manifest.write_bytes(b"{}")
        elif fault == "foreign_manifest":
            raw = manifest.read_bytes()
            manifest.unlink()
            manifest.write_bytes(raw)
            manifest.chmod(0o600)
        elif fault == "foreign_bundle":
            bundle.rename(bundle.with_name("owned-retained"))
            shutil.copytree(bundle.with_name("owned-retained"), bundle)
        elif fault == "extra_file":
            (bundle / "foreign").write_bytes(b"extra")
        if fault == "valid":
            assert module.compensate_public_files(handle) == ()
            assert handle.state == "compensated"
        else:
            with pytest.raises(module.InstallationRefused, match="compensation_refused"):
                module.compensate_public_files(handle)
            assert handle.state == "compensation_refused"
        assert handle.compensation == []  # No per-target row can carry this failure.
        assert snapshot(paths) == before
        assert bundle.exists()


@pytest.mark.parametrize('close_site', ['retained', 'current', 'first_identity'])
@pytest.mark.parametrize('index', range(4))
def test_control_path_slot_descriptor_envelope_and_close_uncertainty(monkeypatch, secure_tmp_path, close_site, index):
    from tests.ops.test_bws_installation_lifecycle import control_path_fixture, configure_preserved_dropin
    from app.ops import bws_installation_lifecycle as lifecycle
    module = importlib.import_module('app.ops.bws_control_installation')
    fixture = control_path_fixture(monkeypatch, secure_tmp_path)
    configure_preserved_dropin(lifecycle, monkeypatch, secure_tmp_path.resolve(), fixture.properties,
                               'dev', count=4, mixed_parents=True)
    selected = Path(fixture.properties['Unit', 'DropInPaths'][index])
    target = selected.stat()
    owned = set()
    original_open, original_close = lifecycle.os.open, lifecycle.os.close
    close_calls = []
    failed_fd = None
    failed_close_index = None
    armed = False
    def tracked_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        owned.add(fd)
        return fd
    def tracked_close(fd):
        nonlocal failed_fd, failed_close_index
        close_calls.append(fd)
        owned.discard(fd)
        info = lifecycle.os.fstat(fd)
        selected_file = (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino)
        original_close(fd)
        if armed and selected_file and failed_fd is None:
            failed_fd = fd
        if fd == failed_fd:
            if failed_close_index is None:
                failed_close_index = len(close_calls) - 1
            raise OSError('synthetic close uncertainty')
    monkeypatch.setattr(lifecycle.os, 'open', tracked_open)
    monkeypatch.setattr(lifecycle.os, 'close', tracked_close)
    with pytest.raises(RuntimeError):
        with fixture.service.retained_runtime():
            fixture.service.qualify_old(**fixture.arguments)
            count = len(fixture.service.control_path_binding.fds)
            assert 4 < count <= lifecycle._control_path_descriptor_bound()
            roots = {'application': _root(module, fixture.roots['application'])}
            backup = _root(module, fixture.roots['backup'])
            changes, _ = _manifest_changes(module, 1)
            peak = module._source_descriptor_peak(roots, changes, backup, 1)
            remaining = module._source_descriptor_peak(roots, changes, backup, 1,
                runtime_fd_already_open=True, control_path_fds_already_open=count)
            assert peak - remaining == count + 1
            monkeypatch.setattr(module, '_source_descriptor_capacity_snapshot', lambda: (0, peak - 1, peak - 1))
            with pytest.raises(module.InstallationRefused, match='descriptor_capacity_insufficient'):
                module._require_source_descriptor_capacity(roots, changes, backup, 1)
            if close_site == 'retained':
                failed_fd = fixture.service.control_path_binding.fds[str(selected)][0]
            close_calls.clear()
            armed = True
            if close_site == 'first_identity':
                retained = {record[0] for record in fixture.service.control_path_binding.fds.values()}
                original_mount = lifecycle._control_path_mount
                def mount(fd, **context):
                    info = lifecycle.os.fstat(fd)
                    if fd not in retained and (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
                        raise OSError('synthetic metadata unavailable before retention')
                    return original_mount(fd, **context)
                monkeypatch.setattr(lifecycle, '_control_path_mount', mount)
            if close_site != 'retained':
                fixture.service.control_path_binding.revalidate()
    assert not owned and not fixture.service.runtime_close_completed
    assert failed_close_index is not None
    assert close_calls[failed_close_index:].count(failed_fd) == 1
    assert not fixture.service.control_path_binding.fds


def _with_new_package(module, args):
    """Add new files below directories that do not exist yet (a new package)."""
    changes, payloads = list(args["changes"]), dict(args["payloads"])
    for name, raw in (("app/retention/__init__.py", b"package\n"),
                      ("app/retention/policy/__init__.py", b"nested\n"),
                      ("app/retention/policy/profile.py", b"profile\n")):
        changes.append(module.Change("application", name, None, None, digest(raw), 0o644))
        payloads[("application", name)] = raw
    return {**args, "changes": tuple(changes), "payloads": payloads}


def test_new_package_directories_are_created_on_apply_and_removed_by_compensation(case):
    module, paths, args = case
    args = _with_new_package(module, args)
    package = paths["application"] / "app/retention"
    before = snapshot(paths)

    handle = module.prepare_public_files(**args)
    # Preparation never creates directories or files.
    assert not package.exists()
    assert snapshot(paths) == before

    module.apply_public_files(handle)
    assert handle.state == "installed"
    assert (package / "policy/profile.py").read_bytes() == b"profile\n"
    for directory in (package, package / "policy"):
        info = directory.stat()
        assert stat.S_IMODE(info.st_mode) == 0o755
        assert (info.st_uid, info.st_gid) == (args["roots"]["application"].uid,
                                              args["roots"]["application"].gid)

    outcomes = dict(module.compensate_public_files(handle))
    assert handle.compensation_complete is True
    assert outcomes["app/retention"] == "removed"
    assert outcomes["app/retention/policy"] == "removed"
    assert not package.exists()
    assert {k: v[:2] for k, v in snapshot(paths).items()} == {k: v[:2] for k, v in before.items()}
    handle.close()


def test_failed_apply_removes_only_its_own_new_package_directories(case, monkeypatch):
    module, paths, args = case
    args = _with_new_package(module, args)
    package = paths["application"] / "app/retention"
    before = snapshot(paths)
    original_link = os.link

    def link(src, dst, **kwargs):
        if dst == "profile.py":
            raise OSError("late publication failure")
        return original_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", link)
    error = refused(module, args)
    assert error.installation.compensation_complete is True
    assert dict(error.installation.compensation)["app/retention"] == "removed"
    assert not package.exists()
    assert {k: v[:2] for k, v in snapshot(paths).items()} == {k: v[:2] for k, v in before.items()}


def test_foreign_directory_after_preparation_refuses_without_adoption(case):
    module, paths, args = case
    args = _with_new_package(module, args)
    handle = module.prepare_public_files(**args)
    foreign = paths["application"] / "app/retention"
    foreign.mkdir(mode=0o755)
    (foreign / "foreign.py").write_bytes(b"foreign\n")

    with pytest.raises(module.InstallationRefused) as raised:
        module.apply_public_files(handle)
    assert raised.value.reason == "directory_refused"
    assert (foreign / "foreign.py").read_bytes() == b"foreign\n"
    assert not (foreign / "__init__.py").exists()
    handle.close()


def test_compensation_keeps_a_created_directory_that_gained_foreign_content(case):
    module, paths, args = case
    args = _with_new_package(module, args)
    handle = module.prepare_public_files(**args)
    module.apply_public_files(handle)
    stray = paths["application"] / "app/retention/policy/stray.py"
    stray.write_bytes(b"foreign\n")

    with pytest.raises(module.InstallationRefused, match="compensation_refused"):
        module.compensate_public_files(handle)
    outcomes = dict(handle.compensation)
    assert handle.compensation_complete is False
    assert outcomes["app/retention/policy/profile.py"] == "removed"
    assert outcomes["app/retention/policy"] == "refused"
    assert outcomes["app/retention"] == "refused"
    assert stray.read_bytes() == b"foreign\n"
    assert not (paths["application"] / "app/retention/policy/profile.py").exists()
    handle.close()


def test_existing_target_below_a_missing_directory_still_refuses(case):
    module, paths, args = case
    changes = list(args["changes"])
    changes.append(module.Change("application", "app/missing/existing.py", "0" * 64, 0o644,
                                 digest(b"x\n"), 0o644))
    payloads = {**args["payloads"], ("application", "app/missing/existing.py"): b"x\n"}
    error = refused(module, {**args, "changes": tuple(changes), "payloads": payloads})
    assert error.reason == "filesystem_refused"
    assert not (paths["application"] / "app/missing").exists()


def test_installation_retains_no_writable_descriptor_on_published_files(case):
    """A writer left open on the installed launcher makes its next exec fail with ETXTBSY."""
    import fcntl

    module, paths, args = case
    with module.install_public_files(**args) as handle:
        assert handle.state == "installed"
        launcher = (paths["launcher"] / "yggdrasil-bws-deploy").stat()
        held = [os.fstat(fd) for fd in handle._fds]
        assert any((info.st_dev, info.st_ino) == (launcher.st_dev, launcher.st_ino) for info in held)
        for fd in handle._fds:
            assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY


_RETIREMENTS = [
    ("_RETIRED_6862",), ("_RETIRED_7122",), ("_RETIRED_7150",),
    ("_RETIRED_7122", "_RETIRED_7150"), ("_RETIRED_6862", "_RETIRED_7122", "_RETIRED_7150"),
]


def _retirement_case(case, monkeypatch, sets=("_RETIRED_6862",)):
    module, paths, args = case
    originals = {}
    for index, name in enumerate(name for group in sets for name in getattr(module, group)):
        data = b"" if index == 0 else f"# synthetic {index}\n".encode()
        originals[name] = data
        path = paths["application"] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o644)
        args["changes"] += (module.Change("application", name, digest(data), 0o644, None, 0o644),)
        args["payloads"][("application", name)] = b""
    for group in sets:
        monkeypatch.setattr(module, group, {k: digest(originals[k]) for k in getattr(module, group)})
    monkeypatch.setattr(module, "_source_descriptor_capacity_snapshot", lambda: (0, 10000, 10000))
    return module, paths, args, originals


@pytest.mark.parametrize("sets", _RETIREMENTS)
def test_retired_sources_require_verified_backup(case, monkeypatch, sets):
    module, paths, args, originals = _retirement_case(case, monkeypatch, sets)
    unrelated = paths["application"] / "app/scripts/start_api.sh"
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_bytes(b"untouched")
    before = snapshot(paths)
    with pytest.raises(module.InstallationRefused, match="manifest_refused"):
        module.prepare_public_files(**args)
    last = args["changes"][-1]
    for invalid in (
        replace(last, before_sha256="0" * 64), replace(last, before_mode=0o755),
        replace(last, root="control"), replace(last, path="app/extra.py"),
        replace(last, after_sha256=digest(b"")),
    ):
        payloads = dict(args["payloads"])
        payloads.pop((last.root, last.path))
        payloads[(invalid.root, invalid.path)] = b""
        with pytest.raises(module.InstallationRefused, match="manifest_refused"):
            module._source_manifest(args["roots"], args["changes"][:-1] + (invalid,),
                                    payloads, args["backup_root"])
    assert not list(paths["backups"].iterdir())
    with module._prepare_full_source_files(**args) as handle:
        assert snapshot(paths) == before
        bundle = Path(handle.bundle_path)
        rows = json.loads((bundle / "manifest.json").read_bytes())
        retired = {row["path"]: row for row in rows if row["after_sha256"] is None}
        assert set(retired) == set(originals)
        for name, data in originals.items():
            row = retired[name]
            assert row["root"] == "application" and row["before"]["mode"] == 0o644
            saved = bundle / row["before"]["file"]
            assert saved.read_bytes() == data and row["before"]["sha256"] == digest(data)
            assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        module.apply_public_files(handle)
        assert handle.state == "installed"
        assert not any((paths["application"] / name).exists() for name in originals)
        assert unrelated.read_bytes() == b"untouched"


@pytest.mark.parametrize("fault", [
    "partial", "restore", "foreign", "backup", "drift", "backup_before", "subset", "hardlink", "symlink",
])
@pytest.mark.parametrize("sets", _RETIREMENTS)
def test_retired_sources_compensate_without_overwriting_drift(case, monkeypatch, fault, sets):
    module, paths, args, originals = _retirement_case(case, monkeypatch, sets)
    root = paths["application"]
    first = root / next(iter(originals))
    with module._prepare_full_source_files(**args) as handle:
        bundle = Path(handle.bundle_path)
        manifest = bundle / "manifest.json"
        if fault == "subset":
            with pytest.raises(module.InstallationRefused, match="target_selection_refused"):
                module.apply_public_files(handle, target_keys=(("application", next(iter(originals))),))
            assert all((root / name).read_bytes() == data for name, data in originals.items())
            return
        if fault in {"hardlink", "symlink"}:
            sibling = first.with_suffix(".foreign")
            if fault == "hardlink":
                os.link(first, sibling)
            else:
                first.rename(sibling)
                first.symlink_to(sibling)
            with pytest.raises(module.InstallationRefused):
                module.apply_public_files(handle)
            assert all((root / name).read_bytes() == data for name, data in originals.items())
            assert sibling.read_bytes() == b""
            return
        if fault in {"drift", "backup_before"}:
            if fault == "drift":
                first.write_bytes(b"foreign")
            else:
                manifest.write_bytes(b"corrupt")
            with pytest.raises(module.InstallationRefused):
                module.apply_public_files(handle)
            assert all((root / name).is_file() for name in originals)
            assert first.read_bytes() == (b"foreign" if fault == "drift" else b"")
            return
        if fault == "partial":
            # Fail a directory sync immediately after the first real unlink.
            sync = os.fsync
            failed = False

            def fail_sync(fd):
                nonlocal failed
                if not failed and not first.exists():
                    failed = True
                    raise OSError("synthetic sync failure")
                sync(fd)

            monkeypatch.setattr(module.os, "fsync", fail_sync)
            with pytest.raises(module.InstallationRefused):
                module.apply_public_files(handle)
            assert failed and handle.compensation_complete
        else:
            module.apply_public_files(handle)
            if fault == "restore":
                module.compensate_public_files(handle)
                assert handle.compensation_complete
            else:
                if fault == "foreign":
                    first.write_bytes(b"foreign")
                else:
                    manifest.write_bytes(b"corrupt")
                with pytest.raises(module.InstallationRefused, match="compensation_refused"):
                    module.compensate_public_files(handle)
                assert not handle.compensation_complete
                if fault == "backup":
                    assert not any((root / name).exists() for name in originals)
                    return
                assert first.read_bytes() == b"foreign"
        for name, data in originals.items():
            path = root / name
            if fault != "foreign" or path != first:
                assert path.read_bytes() == data
                assert stat.S_IMODE(path.stat().st_mode) == 0o644
