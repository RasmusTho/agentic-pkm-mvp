from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
PERMISSION_SCRIPT = REPO_ROOT / "scripts/prepare_instance_state_permissions.sh"


def _private_root(root: Path) -> None:
    root.mkdir(mode=0o700)
    (root / "nested").mkdir(mode=0o700)
    state_file = root / "nested" / "state.json"
    state_file.write_text("{}\n", encoding="utf-8")
    state_file.chmod(0o600)


def _fake_chown(path: Path, *, exit_code: int) -> None:
    path.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' called >> \"${CHOWN_MARKER:?}\"\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _run_permission_script(
    roots: list[Path],
    *,
    fake_bin: Path | None = None,
    marker: Path | None = None,
    uid: int | None = None,
    gid: int | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "LOCAL_UID": str(os.getuid() if uid is None else uid),
            "LOCAL_GID": str(os.getgid() if gid is None else gid),
        }
    )
    if fake_bin is not None:
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
    if marker is not None:
        env["CHOWN_MARKER"] = str(marker)
    return subprocess.run(
        ["bash", str(PERMISSION_SCRIPT), *(str(root) for root in roots)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_matching_private_roots_skip_redundant_chown(tmp_path: Path) -> None:
    roots = [tmp_path / "instance-state", tmp_path / "instance-ownership"]
    for root in roots:
        _private_root(root)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "chown-called"
    _fake_chown(fake_bin / "chown", exit_code=77)

    result = _run_permission_script(roots, fake_bin=fake_bin, marker=marker)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert all(stat.S_IMODE(root.stat().st_mode) == 0o700 for root in roots)


def test_mismatched_roots_fail_closed_when_chown_fails(tmp_path: Path) -> None:
    roots = [tmp_path / "instance-state", tmp_path / "instance-ownership"]
    for root in roots:
        _private_root(root)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "chown-called"
    _fake_chown(fake_bin / "chown", exit_code=42)
    result = _run_permission_script(
        roots,
        fake_bin=fake_bin,
        marker=marker,
        uid=os.getuid() + 1,
    )

    assert result.returncode == 42
    assert marker.read_text(encoding="utf-8").splitlines() == ["called"]


def test_compose_and_dockerfile_wire_permission_helper() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text())
    command = compose["services"]["instance-state-init"]["command"]

    assert command == [
        "/bin/bash",
        "-p",
        "-c",
        "export PATH=/usr/local/bin:/usr/bin:/bin; "
        "/bin/bash -p /app/scripts/prepare_instance_state_permissions.sh /app/instance-state /app/instance-ownership"
        " && /usr/local/bin/python -I -S /app/app/watcher/prepare_heartbeat_ownership.py",
    ]

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/prepare_instance_state_permissions.sh" in dockerfile
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "!scripts/prepare_instance_state_permissions.sh" in dockerignore
    assert (
        "RUN chmod +x scripts/start_api.sh scripts/run_migrations.sh \\\n    scripts/prepare_instance_state_permissions.sh"
        in dockerfile
    )


def _simulate_root_heartbeat(monkeypatch, target: Path) -> None:
    """Model a root-owned source without requiring privileged test execution."""
    from app.watcher import prepare_heartbeat_ownership as migration

    original_stat = os.stat
    original_fstat = os.fstat
    inode = target.stat().st_ino

    class RootOwned:
        def __init__(self, metadata):
            self.metadata = metadata
            self.st_uid = 0

        def __getattr__(self, name):
            return getattr(self.metadata, name)

    def root_stat(path, *args, **kwargs):
        metadata = original_stat(path, *args, **kwargs)
        return (
            RootOwned(metadata) if path == migration._HEARTBEAT and "dir_fd" in kwargs else metadata
        )

    def root_fstat(fd):
        metadata = original_fstat(fd)
        return RootOwned(metadata) if metadata.st_ino == inode else metadata

    monkeypatch.setattr(os, "stat", root_stat)
    monkeypatch.setattr(os, "fstat", root_fstat)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"ts": 123.0, "pid": 42, "status": "running"}\n',
        b"",
        b'{"ts":',
    ],
)
def test_watcher_heartbeat_migration_publishes_preserved_copy(
    tmp_path: Path, monkeypatch, payload: bytes
) -> None:
    from app.watcher import prepare_heartbeat_ownership as migration

    directory = tmp_path / "runtime"
    directory.mkdir(mode=0o700)
    target = directory / "watcher_heartbeat.json"
    target.write_bytes(payload)
    target.chmod(0o666)
    old_inode = target.stat().st_ino
    _simulate_root_heartbeat(monkeypatch, target)
    ownership = []
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: ownership.append((uid, gid)))

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        migration._migrate_heartbeat(fd, os.getuid() + 1, os.getgid())
    finally:
        os.close(fd)

    assert target.read_bytes() == payload
    assert target.stat().st_ino != old_inode
    assert stat.S_IMODE(target.stat().st_mode) == 0o666
    assert ownership == [(os.getuid() + 1, os.getgid())]
    assert list(directory.iterdir()) == [target]


def test_watcher_heartbeat_migration_failure_preserves_source(tmp_path: Path, monkeypatch) -> None:
    from app.watcher import prepare_heartbeat_ownership as migration

    directory = tmp_path / "runtime"
    directory.mkdir(mode=0o700)
    target = directory / "watcher_heartbeat.json"
    target.write_bytes(b'{"ts": 123.0}')
    _simulate_root_heartbeat(monkeypatch, target)

    def refuse_chown(*args):
        raise PermissionError("chown denied")

    monkeypatch.setattr(os, "fchown", refuse_chown)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(PermissionError, match="chown denied"):
            migration._migrate_heartbeat(fd, os.getuid() + 1, os.getgid())
    finally:
        os.close(fd)
    assert target.read_bytes() == b'{"ts": 123.0}'
    assert list(directory.iterdir()) == [target]


def test_watcher_heartbeat_migration_rejects_links(tmp_path: Path) -> None:
    from app.watcher import prepare_heartbeat_ownership as migration

    directory = tmp_path / "runtime"
    directory.mkdir()
    target = directory / "watcher_heartbeat.json"
    other = tmp_path / "other"
    other.write_text('{"ts": 123.0}', encoding="utf-8")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        target.symlink_to(other)
        with pytest.raises(ValueError, match="single-link regular"):
            migration._migrate_heartbeat(fd, os.getuid(), os.getgid())
        target.unlink()
        os.link(other, target)
        with pytest.raises(ValueError, match="single-link regular"):
            migration._migrate_heartbeat(fd, os.getuid(), os.getgid())
    finally:
        os.close(fd)
    assert other.read_text(encoding="utf-8") == '{"ts": 123.0}'


def test_permission_preflight_ignores_python_path(tmp_path: Path) -> None:
    root = tmp_path / "private"
    _private_root(root)
    injected = tmp_path / "injected"
    injected.mkdir()
    marker = tmp_path / "executed"
    (injected / "sitecustomize.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env.update(LOCAL_UID=str(os.getuid()), LOCAL_GID=str(os.getgid()), PYTHONPATH=str(injected))
    result = subprocess.run(
        ["bash", str(PERMISSION_SCRIPT), str(root)], env=env, text=True, capture_output=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert "python -I -S -" in PERMISSION_SCRIPT.read_text(encoding="utf-8")


def test_concurrent_heartbeat_initializers_do_not_overwrite_each_other(
    tmp_path: Path, monkeypatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.watcher import prepare_heartbeat_ownership as migration

    directory = tmp_path / "runtime"
    directory.mkdir(mode=0o700)
    target = directory / "watcher_heartbeat.json"
    target.write_bytes(b'{"ts": 123.0}')
    _simulate_root_heartbeat(monkeypatch, target)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    replacing = Event()
    second_lock = Event()
    original_replace = os.replace
    original_flock = migration.fcntl.flock

    def observe_replace(*args, **kwargs):
        replacing.set()
        assert second_lock.wait(5)
        return original_replace(*args, **kwargs)

    def observe_flock(*args):
        # Let the first initializer go on only after the second one has tried
        # the lock. Signalled earlier, the first could release it in between.
        contending = replacing.is_set()
        try:
            return original_flock(*args)
        finally:
            if contending:
                second_lock.set()

    monkeypatch.setattr(os, "replace", observe_replace)
    monkeypatch.setattr(migration.fcntl, "flock", observe_flock)

    def migrate() -> None:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            migration._migrate_heartbeat(fd, os.getuid() + 1, os.getgid())
        finally:
            os.close(fd)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(migrate)
        assert replacing.wait(5)
        second = pool.submit(migrate)
        first.result(timeout=10)
        with pytest.raises(BlockingIOError):
            second.result(timeout=10)
    assert target.read_bytes() == b'{"ts": 123.0}'
    assert list(directory.iterdir()) == [target]
