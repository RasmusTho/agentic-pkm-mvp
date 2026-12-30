"""One-shot migration of the canonical shared watcher heartbeat.

Invoked only by the root instance-state-init service. No path arguments or
environment overrides are accepted for the privileged filesystem operation.
"""

from __future__ import annotations

import fcntl
import os
import secrets
import stat
import sys

_RUNTIME_DIRECTORY = "/app/tmp"
_HEARTBEAT = "watcher_heartbeat.json"
_MAX_HEARTBEAT_BYTES = 1024 * 1024


def _identity(name: str) -> int:
    value = os.environ.get(name, "")
    if not value.isascii() or not value.isdecimal() or not 0 <= int(value) < 2**32 - 1:
        raise ValueError(f"{name} must be a numeric uid/gid")
    return int(value)


def _fingerprint(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_nlink,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_mode,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _migrate_heartbeat(directory_fd: int, uid: int, gid: int) -> None:
    try:
        initial = os.stat(_HEARTBEAT, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
        raise ValueError("watcher heartbeat must be a single-link regular file")
    if initial.st_uid == uid:
        return
    if initial.st_uid != 0:
        raise ValueError("watcher heartbeat has an unexpected owner")

    directory = os.fstat(directory_fd)
    if directory.st_uid != os.geteuid() or (
        directory.st_mode & 0o022 and not directory.st_mode & stat.S_ISVTX
    ):
        raise ValueError(
            "runtime directory must be supervisor-owned and protected from entry replacement"
        )

    source_fd = os.open(
        _HEARTBEAT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
    )
    try:
        # Serialize simultaneous initializers on the old inode. A waiter must
        # recheck the name after acquiring the lock because it may be replaced.
        fcntl.flock(source_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = os.stat(_HEARTBEAT, dir_fd=directory_fd, follow_symlinks=False)
        if _fingerprint(current) != _fingerprint(initial):
            raise ValueError("watcher heartbeat changed before migration")
        if _fingerprint(os.fstat(source_fd)) != _fingerprint(initial):
            raise ValueError("watcher heartbeat changed before migration")
        with os.fdopen(os.dup(source_fd), "rb") as source:
            data = source.read(_MAX_HEARTBEAT_BYTES + 1)
        if len(data) > _MAX_HEARTBEAT_BYTES:
            raise ValueError("watcher heartbeat exceeds migration size limit")
        # A legacy writer may have crashed after truncation. Preserve its bytes
        # without interpreting them; the next normal heartbeat replaces them.
        if _fingerprint(os.fstat(source_fd)) != _fingerprint(initial):
            raise ValueError("watcher heartbeat changed during migration")

        # Keep the new inode private until publication, even after fchown.
        # A pinned directory descriptor avoids following any substituted path.
        stage = ".watcher-heartbeat-init-" + secrets.token_hex(16)
        os.mkdir(stage, 0o700, dir_fd=directory_fd)
        stage_fd: int | None = None
        try:
            stage_fd = os.open(
                stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            stage_stat = os.fstat(stage_fd)
            if stage_stat.st_uid != os.geteuid() or stat.S_IMODE(stage_stat.st_mode) != 0o700:
                raise ValueError("unsafe heartbeat migration staging directory")
            output_fd = os.open(
                "heartbeat",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=stage_fd,
            )
            try:
                with os.fdopen(os.dup(output_fd), "wb") as output:
                    output.write(data)
                old_mode = stat.S_IMODE(initial.st_mode)
                other = old_mode & 0o006
                group = old_mode & 0o060 if initial.st_gid == gid else other << 3
                os.fchown(output_fd, uid, gid)
                os.fchmod(output_fd, 0o600 | group | other)
                current = os.stat(_HEARTBEAT, dir_fd=directory_fd, follow_symlinks=False)
                if _fingerprint(current) != _fingerprint(initial):
                    raise ValueError("watcher heartbeat changed before publication")
                os.replace("heartbeat", _HEARTBEAT, src_dir_fd=stage_fd, dst_dir_fd=directory_fd)
            finally:
                os.close(output_fd)
                try:
                    os.unlink("heartbeat", dir_fd=stage_fd)
                except FileNotFoundError:
                    pass
        finally:
            if stage_fd is not None:
                os.close(stage_fd)
            os.rmdir(stage, dir_fd=directory_fd)
    finally:
        os.close(source_fd)


def main() -> int:
    if len(sys.argv) != 1 or os.geteuid() != 0:
        print(
            "watcher heartbeat ownership: root one-shot without arguments required", file=sys.stderr
        )
        return 1
    try:
        uid, gid = _identity("LOCAL_UID"), _identity("LOCAL_GID")
        directory_fd = os.open(_RUNTIME_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _migrate_heartbeat(directory_fd, uid, gid)
        finally:
            os.close(directory_fd)
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"watcher heartbeat ownership migration failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
