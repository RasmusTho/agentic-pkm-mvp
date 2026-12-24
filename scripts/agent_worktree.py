#!/usr/bin/env python3
"""Registered lifecycle and fail-closed cleanup guard for agent worktrees."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import json
import math
import os
import re
import selectors
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, TypeGuard, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import git_hygiene


REGISTRY_SCHEMA = "agentic-pkm.agent-worktree-registry.v1"
DEFAULT_TTL_SECONDS = 4 * 60 * 60
GENERATION_MARKER = "agent-worktree-generation"
# Bounds the path->branch history carried across worktree-path reuse, trading a
# bounded record size against completeness. No reuse count can guarantee every
# live lease is covered -- lease liveness is time-bound, and `expires_at: None`
# never expires -- so this is a pragmatic depth, not a proof. A branch displaced
# more than this many reuses back from the same canonical path loses its
# `worktree:<path>` preservation; the blast radius is the same bounded one this
# carry exists to fix (a merged branch ref deleted early, recoverable from the
# remote), and this repo randomizes worktree paths, so repeated reuse of one
# canonical path is not the normal shape.
MAX_PRIOR_BINDINGS = 8
# Transfer and move snapshots live inside the existing lifecycle record. Refuse
# rather than silently truncate an ownership chain that exceeds this bound.
MAX_TRANSFER_HISTORY = 32
RECOVERY_MAX_FILES = 8192
RECOVERY_MAX_CONTENT_BYTES = 128 * 1024 * 1024
RECOVERY_MAX_GIT_BYTES = 4 * 1024 * 1024
RECOVERY_MAX_DISCOVERY_ENTRIES = 65536
RECOVERY_GIT_TIMEOUT = 10.0
RECOVERY_GIT_ALLOCATION_LIMIT = 4 * 1024 * 1024


class WorktreeLifecycleError(RuntimeError):
    """A worktree lifecycle operation is not safe or authorized."""


@dataclass(frozen=True)
class _RecoverySnapshot:
    fd: int
    device: int
    mountpoint: Path
    identity: str


_RECOVERY_SNAPSHOT: ContextVar[_RecoverySnapshot | None] = ContextVar("recovery_snapshot", default=None)


class _DarwinStatfs(ctypes.Structure):
    # Darwin's 64-bit struct statfs, from <sys/mount.h>.
    _fields_ = [
        ("block_size", ctypes.c_uint32), ("io_size", ctypes.c_int32),
        ("counts", ctypes.c_uint64 * 5), ("fsid", ctypes.c_int32 * 2),
        ("owner", ctypes.c_uint32), ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32), ("subtype", ctypes.c_uint32),
        ("filesystem", ctypes.c_char * 16),
        ("mountpoint", ctypes.c_char * 1024), ("source", ctypes.c_char * 1024),
        ("extended_flags", ctypes.c_uint32), ("reserved", ctypes.c_uint32 * 7),
    ]


def _recovery_snapshot_identity(fd: int, mountpoint: Path) -> str:
    if sys.platform != "darwin" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise WorktreeLifecycleError("recovery requires a verified read-only APFS snapshot")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        statfs = getattr(libc, "fstatfs$INODE64", libc.fstatfs)
        statfs.argtypes = [ctypes.c_int, ctypes.POINTER(_DarwinStatfs)]
        statfs.restype = ctypes.c_int
        info = _DarwinStatfs()
        # MNT_RDONLY and MNT_SNAPSHOT must both be reported on the open mount.
        required = 0x00000001 | 0x40000000
        if (statfs(fd, ctypes.byref(info)) != 0 or info.flags & required != required
                or info.filesystem != b"apfs" or info.mountpoint != os.fsencode(mountpoint)
                or not info.source):
            raise WorktreeLifecycleError("recovery requires a verified read-only APFS snapshot mount root")
        return hashlib.sha256(struct.pack("=ii", *info.fsid) + info.source).hexdigest()
    except (AttributeError, OSError) as exc:
        raise WorktreeLifecycleError("recovery could not verify the read-only snapshot") from exc


def _recovery_same_filesystem(info: os.stat_result) -> None:
    snapshot = _RECOVERY_SNAPSHOT.get()
    if snapshot is not None and info.st_dev != snapshot.device:
        raise WorktreeLifecycleError("recovery input crossed a snapshot filesystem boundary")


def _recovery_git(worktree: Path, *args: str, index_fd: int | None = None,
                  gitdir: Path | None = None, objects: Path | None = None,
                  input_data: bytes | None = None, allow_missing: bool = False,
                  worktree_fd: int | None = None,
                  bare: bool = False, policy_fds: tuple[int, ...] = ()) -> bytes:
    """Bound a read-only Git probe; never return stderr or invoke candidate helpers."""
    own_root_fd = worktree_fd is None
    try:
        root_fd = _recovery_directory(worktree) if own_root_fd else worktree_fd
    except OSError as exc:
        raise WorktreeLifecycleError("recovery worktree is unavailable") from exc
    assert root_fd is not None
    # Use platform executables even when the caller's PATH points into a
    # recovered checkout. An isolated launcher enters the open directory.
    command = ["/usr/bin/python3", "-I", "-S", "-c",
               "import os,sys;os.fchdir(int(sys.argv[1]));os.execv(sys.argv[2],sys.argv[2:])",
               str(root_fd), "/usr/bin/git", "--no-optional-locks", "--no-replace-objects",
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "status.renames=false",
               *args]
    try:
        # No inherited Git tracing, editor, dynamic-loader or shell settings may
        # create files, execute candidate helpers or leak the observed paths.
        env = {"PATH": os.defpath, "LC_ALL": "C", "HOME": str(gitdir or worktree),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
               "GIT_ALLOC_LIMIT": str(RECOVERY_GIT_ALLOCATION_LIMIT)}
        if gitdir is not None:
            if objects is None:
                raise WorktreeLifecycleError("recovery Git object directory is missing")
            env.update({"GIT_DIR": str(gitdir), "GIT_OBJECT_DIRECTORY": str(objects),
                        "GIT_TERMINAL_PROMPT": "0"})
            if bare:
                env["GIT_IMPLICIT_WORK_TREE"] = "0"
            else:
                env["GIT_WORK_TREE"] = "."
        pass_fds = (root_fd, *policy_fds)
        if index_fd is not None:
            env["GIT_INDEX_FILE"] = f"/dev/fd/{index_fd}"
            pass_fds = (*pass_fds, index_fd)
        process = subprocess.Popen(command, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, pass_fds=pass_fds)
        assert process.stdout is not None
        writer = None
        feed_error: list[BaseException] = []
        if input_data is not None:
            assert process.stdin is not None
            def feed() -> None:
                try:
                    assert process.stdin is not None
                    process.stdin.write(input_data)
                    process.stdin.close()
                except (BrokenPipeError, OSError) as exc:
                    feed_error.append(exc)
            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
        try:
            deadline = time.monotonic() + RECOVERY_GIT_TIMEOUT
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise WorktreeLifecycleError("recovery Git observation timed out")
                    chunk = os.read(process.stdout.fileno(), min(65536, RECOVERY_MAX_GIT_BYTES + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > RECOVERY_MAX_GIT_BYTES:
                        raise WorktreeLifecycleError("recovery Git observation exceeds its byte bound")
            code = process.wait(timeout=max(0.001, deadline - time.monotonic()))
            if code != 0 and not (allow_missing and code == 1):
                raise WorktreeLifecycleError("recovery Git observation is unavailable")
            if writer is not None:
                writer.join(timeout=max(0.001, deadline - time.monotonic()))
                if writer.is_alive() or feed_error:
                    raise WorktreeLifecycleError("recovery Git input was not consumed")
            return bytes(output)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()
            if writer is not None:
                writer.join(timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeLifecycleError("recovery Git observation is unavailable") from exc
    finally:
        if own_root_fd:
            os.close(root_fd)


class _RecoveryPolicyGuard:
    """Recheck source identities before opening or reading selected content."""

    def __init__(self) -> None:
        self.paths: dict[Path, tuple[Any, ...]] = {}
        self.roots: list[tuple[int, str, tuple[int, ...] | None]] = []

    @staticmethod
    def _state(path: Path) -> tuple[Any, ...]:
        parent = path.parent
        while True:
            try:
                fd = _recovery_directory(parent)
                break
            except FileNotFoundError:
                if parent == parent.parent:
                    raise
                parent = parent.parent
        try:
            parent_info = _recovery_file_identity(os.fstat(fd))
            try:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False) if parent == path.parent else None
            except FileNotFoundError:
                info = None
            return (parent, parent_info, _recovery_file_identity(info) if info is not None else None)
        finally:
            os.close(fd)

    def remember(self, path: Path, expected: tuple[int, ...] | None) -> None:
        state = self._state(path)
        if state[2] != expected or (path in self.paths and self.paths[path] != state):
            raise WorktreeLifecycleError("recovery policy changed during observation")
        self.paths[path] = state

    def remember_current(self, path: Path) -> None:
        state = self._state(path)
        self.remember(path, state[2])

    def remember_root(self, fd: int, name: str, expected: tuple[int, ...] | None) -> None:
        try:
            actual = _recovery_file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False))
        except FileNotFoundError:
            actual = None
        if actual != expected:
            raise WorktreeLifecycleError("recovery policy changed during observation")
        self.roots.append((fd, name, expected))

    def verify(self) -> None:
        try:
            if any(self._state(path) != expected for path, expected in self.paths.items()):
                raise WorktreeLifecycleError("recovery policy changed during observation")
            for fd, name, expected in self.roots:
                try:
                    actual = _recovery_file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False))
                except FileNotFoundError:
                    actual = None
                if actual != expected:
                    raise WorktreeLifecycleError("recovery policy changed during observation")
        except OSError as exc:
            raise WorktreeLifecycleError("recovery policy changed or became unavailable") from exc

    def digest(self) -> str:
        paths = [[str(path), str(state[0]), state[1], state[2]]
                 for path, state in sorted(self.paths.items(), key=lambda item: os.fsencode(item[0]))]
        roots = [[name, identity] for _fd, name, identity in self.roots]
        payload = json.dumps({"paths": paths, "roots": roots}, sort_keys=True).encode()
        return hashlib.sha256(payload).hexdigest()


def _recovery_metadata(
    path: Path, limit: int, *, guard: _RecoveryPolicyGuard | None = None,
    exclude: tuple[os.stat_result, ...] = (),
) -> bytes:
    """Read small regular metadata without following any path component."""
    try:
        parent = _recovery_directory(path.parent, exclude=exclude)
        try:
            declared = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            _recovery_same_filesystem(declared)
            if not stat.S_ISREG(declared.st_mode) or declared.st_size > limit or declared.st_nlink != 1:
                raise WorktreeLifecycleError("recovery metadata is unsupported or oversized")
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                 dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(descriptor, "rb") as handle:
            before = os.fstat(handle.fileno())
            _recovery_same_filesystem(before)
            if _recovery_file_identity(before) != _recovery_file_identity(declared):
                raise WorktreeLifecycleError("recovery metadata changed before observation")
            data = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
            if len(data) > limit or _recovery_file_identity(before) != _recovery_file_identity(after):
                raise WorktreeLifecycleError("recovery metadata changed during observation")
            if guard is not None:
                guard.remember(path, _recovery_file_identity(after))
            return data
    except OSError as exc:
        raise WorktreeLifecycleError("recovery metadata is unavailable") from exc


def _recovery_optional_metadata(
    path: Path, limit: int, *, guard: _RecoveryPolicyGuard | None = None,
    exclude: tuple[os.stat_result, ...] = (),
) -> bytes | None:
    try:
        return _recovery_metadata(path, limit, guard=guard, exclude=exclude)
    except WorktreeLifecycleError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            if guard is not None:
                guard.remember(path, None)
            return None
        raise


def _recovery_refuse_existing(path: Path, guard: _RecoveryPolicyGuard | None = None) -> None:
    """Reject an unsupported metadata path without opening it or following links."""
    try:
        parent = _recovery_directory(path.parent)
        try:
            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        finally:
            os.close(parent)
    except FileNotFoundError:
        if guard is not None:
            guard.remember(path, None)
        return
    except OSError as exc:
        raise WorktreeLifecycleError("recovery metadata path is unavailable or unsupported") from exc
    raise WorktreeLifecycleError("recovery external Git object stores are unsupported")


def _recovery_directory(path: Path, *, exclude: tuple[os.stat_result, ...] = ()) -> int:
    if not path.is_absolute() or ".." in path.parts:
        raise WorktreeLifecycleError("recovery metadata path is ambiguous")
    snapshot = _RECOVERY_SNAPSHOT.get()
    fd = os.dup(snapshot.fd) if snapshot is not None else os.open(
        "/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    )
    try:
        excluded = {(info.st_dev, info.st_ino) for info in exclude}
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            _recovery_same_filesystem(info)
            if (info.st_dev, info.st_ino) in excluded:
                raise WorktreeLifecycleError("recovery control inputs must be outside the candidate worktree")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _recovery_objects(common: Path) -> Iterator[int]:
    path = common / "objects"
    snapshot = _RECOVERY_SNAPSHOT.get()
    root = _recovery_directory(path)
    try:
        if snapshot is not None and _recovery_snapshot_identity(root, snapshot.mountpoint) != snapshot.identity:
            raise WorktreeLifecycleError("recovery snapshot object directory could not be bound")
        pending = [""]
        count = size = 0
        while pending:
            relative = pending.pop()
            fd = _recovery_directory(path / relative)
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        name = f"{relative}/{entry.name}" if relative else entry.name
                        count += 1
                        size += len(os.fsencode(name)) + 1
                        if count > RECOVERY_MAX_DISCOVERY_ENTRIES or size > RECOVERY_MAX_GIT_BYTES:
                            raise WorktreeLifecycleError("recovery object directory exceeds its discovery bound")
                        info = entry.stat(follow_symlinks=False)
                        _recovery_same_filesystem(info)
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(name)
                        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise WorktreeLifecycleError("recovery snapshot object storage is unsupported")
            finally:
                os.close(fd)
        yield root
    finally:
        os.close(root)


def _recovery_gitdirs(
    worktree: Path, *, exclude: tuple[os.stat_result, ...] = ()
) -> tuple[Path, Path]:
    """Resolve Git's small administrative pointers without asking Git to load config."""
    try:
        root_fd = _recovery_directory(worktree, exclude=exclude)
        try:
            excluded = (*exclude, os.fstat(root_fd))
            info = os.stat(".git", dir_fd=root_fd, follow_symlinks=False)
        finally:
            os.close(root_fd)
        dotgit = worktree / ".git"
        if stat.S_ISDIR(info.st_mode):
            return dotgit, dotgit
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorktreeLifecycleError("recovery Git directory pointer is unsupported")
        raw = _recovery_metadata(dotgit, 4096)
        if not raw.startswith(b"gitdir: ") or raw.count(b"\n") > 1 or b"\0" in raw:
            raise WorktreeLifecycleError("recovery Git directory pointer is malformed")
        gitdir = Path(os.fsdecode(raw[8:].removesuffix(b"\n")))
        if not gitdir.is_absolute() or ".." in gitdir.parts:
            raise WorktreeLifecycleError("recovery requires an absolute Git directory without parent components")
        fd = _recovery_directory(gitdir, exclude=excluded)
        os.close(fd)
        common_raw = _recovery_metadata(gitdir / "commondir", 4096, exclude=excluded)
        if not common_raw or common_raw.count(b"\n") > 1 or b"\0" in common_raw:
            raise WorktreeLifecycleError("recovery common Git directory pointer is malformed")
        common_pointer = os.fsdecode(common_raw.removesuffix(b"\n"))
        common = Path(common_pointer)
        if common_pointer == "../.." and gitdir.parent.name == "worktrees":
            # The already opened linked admin directory gives these two
            # parents an exact meaning without resolving any symlinks.
            common = gitdir.parent.parent
        elif not common.is_absolute() or ".." in common.parts:
            raise WorktreeLifecycleError("recovery common Git directory pointer is unsupported")
        fd = _recovery_directory(common, exclude=excluded)
        os.close(fd)
        return gitdir, common
    except OSError as exc:
        raise WorktreeLifecycleError("recovery Git directory is unavailable or unsupported") from exc


def _recovery_head(gitdir: Path, common: Path, expected: str, guard: _RecoveryPolicyGuard) -> str:
    head = _recovery_metadata(gitdir / "HEAD", 4096, guard=guard).removesuffix(b"\n")
    if not head.startswith(b"ref: refs/heads/"):
        raise WorktreeLifecycleError("recovery worktree branch is unsupported")
    ref = os.fsdecode(head[len(b"ref: "):])
    if any(part in {"", ".", "..", ".git"} for part in ref.split("/")):
        raise WorktreeLifecycleError("recovery worktree branch is malformed")
    raw = _recovery_optional_metadata(common / ref, 4096, guard=guard)
    if raw is None:
        packed = _recovery_optional_metadata(common / "packed-refs", RECOVERY_MAX_GIT_BYTES, guard=guard)
        matches = [] if packed is None else [line.split(b" ", 1)[0] for line in packed.splitlines()
                                            if line.endswith(b" " + os.fsencode(ref))]
        if len(matches) != 1:
            raise WorktreeLifecycleError("recovery branch reference is unavailable or malformed")
        raw = matches[0]
    actual = raw.removesuffix(b"\n").decode("ascii")
    if actual != expected:
        raise WorktreeLifecycleError("recovery HEAD differs from the expected candidate")
    return actual


def _recovery_file_identity(info: os.stat_result) -> tuple[int, ...]:
    # Reads can update atime. It is not candidate drift or writer evidence.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _recovery_target(cwd: Path, worktree: Path, *, owner: str, branch: str,
                     generation: str) -> tuple[dict[str, Any], bytes]:
    gitdir, common = _recovery_registered_gitdirs(cwd, worktree)
    path = common / "agent-worktrees.json"
    try:
        registry_bytes = _recovery_metadata(path, RECOVERY_MAX_GIT_BYTES)
        payload = json.loads(registry_bytes)
    except (ValueError, TypeError, RecursionError) as exc:
        raise WorktreeLifecycleError("recovery registry is invalid") from exc
    if (not isinstance(payload, dict) or payload.get("schema") != REGISTRY_SCHEMA
            or not isinstance(payload.get("worktrees"), dict)):
        raise WorktreeLifecycleError("recovery registry is invalid")
    record = _validate_authority_record(str(worktree), payload["worktrees"].get(str(worktree)))
    if (record.get("owner") != owner or record.get("branch") != branch
            or record.get("generation") != generation or record.get("status") != "active"):
        raise WorktreeLifecycleError("recovery target differs from the expected registration")
    actual_path, actual_branch = _recovery_worktree_identity(cwd, worktree)
    actual_generation = _recovery_metadata(gitdir / GENERATION_MARKER, 128).decode("ascii").strip()
    if actual_path != worktree or actual_branch != branch or actual_generation != generation:
        raise WorktreeLifecycleError("recovery worktree identity changed")
    return record, registry_bytes


def _recovery_registered_gitdirs(cwd: Path, worktree: Path) -> tuple[Path, Path]:
    gitdir, common = _recovery_gitdirs(worktree)
    if worktree == cwd:
        cwd_common = common
    else:
        fd = _recovery_directory(worktree)
        try:
            _cwd_gitdir, cwd_common = _recovery_gitdirs(cwd, exclude=(os.fstat(fd),))
        finally:
            os.close(fd)
    if (common != cwd_common or gitdir.parent != common / "worktrees"
            or gitdir == common):
        raise WorktreeLifecycleError("worktree is not registered with this repository")
    return gitdir, common


def _recovery_worktree_identity(cwd: Path, worktree: Path) -> tuple[Path, str]:
    """Validate both directions of the linked-worktree administrative identity."""
    gitdir, _common = _recovery_registered_gitdirs(cwd, worktree)
    backlink = _recovery_metadata(gitdir / "gitdir", 4096).removesuffix(b"\n")
    if os.fsdecode(backlink) != str(worktree / ".git"):
        raise WorktreeLifecycleError("recovery worktree identity changed")
    head = _recovery_metadata(gitdir / "HEAD", 4096).removesuffix(b"\n")
    if not head.startswith(b"ref: refs/heads/"):
        raise WorktreeLifecycleError("recovery worktree branch is unsupported")
    branch = os.fsdecode(head[len(b"ref: refs/heads/"):])
    if not branch or any(part in {"", ".", "..", ".git"} for part in branch.split("/")):
        raise WorktreeLifecycleError("recovery worktree branch is malformed")
    return worktree, branch


@contextmanager
def _recovery_parent(root_fd: int, name: str, *,
                     directories: dict[str, tuple[int, ...]] | None = None) -> Iterator[tuple[int, str]]:
    descriptor = os.dup(root_fd)
    try:
        if directories is not None and _recovery_file_identity(os.fstat(descriptor)) != directories.get(""):
            raise WorktreeLifecycleError("recovery policy changed in the worktree directory")
        parts = name.split("/")
        current = ""
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            _recovery_same_filesystem(os.fstat(descriptor))
            current = f"{current}/{part}" if current else part
            if directories is not None and _recovery_file_identity(os.fstat(descriptor)) != directories.get(current):
                raise WorktreeLifecycleError("recovery policy changed in a candidate directory")
        yield descriptor, parts[-1]
    finally:
        os.close(descriptor)


def _recovery_index(data: bytes, object_length: int) -> dict[str, tuple[int, str]]:
    """Validate a bounded v2/v3 index without following split-index dependencies."""
    oid_bytes = object_length // 2
    if oid_bytes not in {20, 32} or len(data) < 12 + oid_bytes or data[:4] != b"DIRC":
        raise WorktreeLifecycleError("recovery index is unsupported or malformed")
    version, count = struct.unpack_from(">II", data, 4)
    if version not in {2, 3} or count > RECOVERY_MAX_FILES:
        raise WorktreeLifecycleError("recovery index is unsupported or oversized")
    end = len(data) - oid_bytes
    checksum = hashlib.new("sha1" if oid_bytes == 20 else "sha256", usedforsecurity=False)
    checksum.update(data[:end])
    if checksum.digest() != data[end:]:
        raise WorktreeLifecycleError("recovery index checksum is invalid")
    result: dict[str, tuple[int, str]] = {}
    offset = 12
    previous_name: bytes | None = None
    for _ in range(count):
        start = offset
        flags_offset = offset + 40 + oid_bytes
        if flags_offset + 2 > end:
            raise WorktreeLifecycleError("recovery index is malformed")
        mode = struct.unpack_from(">I", data, offset + 24)[0]
        oid = data[offset + 40:flags_offset].hex()
        flags = struct.unpack_from(">H", data, flags_offset)[0]
        offset = flags_offset + 2
        if flags & 0xB000:  # assume-unchanged or nonzero merge stage
            raise WorktreeLifecycleError("recovery index flags are unsupported")
        if flags & 0x4000:
            if version < 3 or offset + 2 > end:
                raise WorktreeLifecycleError("recovery index flags are malformed")
            extended = struct.unpack_from(">H", data, offset)[0]
            offset += 2
            if extended:  # includes intent-to-add and skip-worktree
                raise WorktreeLifecycleError("recovery index flags are unsupported")
        nul = data.find(b"\0", offset, end)
        if nul < 0:
            raise WorktreeLifecycleError("recovery index is malformed")
        raw_name = data[offset:nul]
        name = os.fsdecode(raw_name)
        if (mode not in {0o100644, 0o100755} or not name or name.startswith("/")
                or any(part in {"", ".", "..", ".git"} for part in name.split("/"))
                or (flags & 0xFFF != 0xFFF and flags & 0xFFF != len(raw_name))
                or (previous_name is not None and raw_name <= previous_name)
                or name in result):
            raise WorktreeLifecycleError("recovery index entry is unsupported or malformed")
        offset = start + ((nul + 1 - start + 7) & ~7)
        if offset > end or any(data[nul:offset]):
            raise WorktreeLifecycleError("recovery index padding is malformed")
        result[name] = (mode, oid)
        previous_name = raw_name
    while offset < end:
        if offset + 8 > end:
            raise WorktreeLifecycleError("recovery index extension is malformed")
        signature = data[offset:offset + 4]
        size = struct.unpack_from(">I", data, offset + 4)[0]
        offset += 8
        if not (65 <= signature[0] <= 90) or offset + size > end:
            # Mandatory extensions include split and sparse index dependencies.
            raise WorktreeLifecycleError("recovery index extension is unsupported or malformed")
        offset += size
    return result


def _recovery_system_configs(worktree: Path, sandbox: Path, root_fd: int) -> tuple[Path, ...]:
    if sys.platform != "darwin":
        return (Path("/etc/gitconfig"),)
    # Apple Git loads the toolchain's shared config first, then /etc/gitconfig.
    # On a Data-volume snapshot the system /etc alias is /private/etc.
    # --exec-path prints the platform toolchain location without opening config.
    output = _recovery_git(
        worktree, "--exec-path", gitdir=sandbox, objects=sandbox / "objects", worktree_fd=root_fd,
    )
    if not output.endswith(b"\n") or output.count(b"\n") != 1 or b"\0" in output:
        raise WorktreeLifecycleError("recovery Apple Git configuration layout is malformed")
    exec_path = Path(os.fsdecode(output[:-1]))
    if (not exec_path.is_absolute() or ".." in exec_path.parts
            or exec_path.parts[-3:] != ("usr", "libexec", "git-core")):
        raise WorktreeLifecycleError("recovery Apple Git configuration layout is unsupported")
    return (exec_path.parent.parent / "share/git-core/gitconfig", Path("/private/etc/gitconfig"))


def _recovery_config(worktree: Path, gitdir: Path, common: Path,
                     sandbox: Path, root_fd: int, guard: _RecoveryPolicyGuard,
                     object_length: int) -> dict[str, str]:
    """Read relevant configuration from bounded snapshots without following includes."""
    if any(key.startswith("GIT_CONFIG_") for key in os.environ):
        raise WorktreeLifecycleError("recovery Git configuration overrides are unsupported")
    keys = (r"^(core\.(excludesfile|ignorecase|precomposeunicode|repositoryformatversion|worktree|bare)"
            r"|extensions\..*|include\..*|includeif\..*)$")
    settings: dict[str, str] = {}

    def parse(raw: bytes) -> dict[str, str]:
        output = _recovery_git(worktree, "config", "-z", "--file", "-", "--no-includes", "--get-regexp", keys,
                               gitdir=sandbox, objects=sandbox / "objects", input_data=raw,
                               allow_missing=True, worktree_fd=root_fd)
        if output and not output.endswith(b"\0"):
            raise WorktreeLifecycleError("recovery Git configuration is malformed")
        parsed: dict[str, str] = {}
        for item in output.split(b"\0")[:-1]:
            key, separator, value = item.partition(b"\n")
            if not separator:
                raise WorktreeLifecycleError("recovery Git configuration is malformed")
            name = os.fsdecode(key).lower()
            if name.startswith("include.") or name.startswith("includeif."):
                raise WorktreeLifecycleError("recovery Git configuration includes are unsupported")
            parsed[name] = os.fsdecode(value)
        return parsed

    system_configs = _recovery_system_configs(worktree, sandbox, root_fd)
    home = Path(os.environ.get("HOME", ""))
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
    if not home.is_absolute() or not xdg.is_absolute():
        raise WorktreeLifecycleError("recovery Git configuration path is unsupported")
    excluded = (os.fstat(root_fd),)
    if _RECOVERY_SNAPSHOT.get() is not None:
        # A home or an explicitly relocated XDG directory outside the captured
        # layout must not look like a collection of absent optional rules.
        for system_path in system_configs:
            os.close(_recovery_directory(system_path.parent, exclude=excluded))
        os.close(_recovery_directory(home, exclude=excluded))
        if not xdg.is_relative_to(home):
            os.close(_recovery_directory(xdg, exclude=excluded))
    repository_config = common / "config"
    sources = [*system_configs, xdg / "git" / "config", home / ".gitconfig", repository_config]
    enabled = "false"
    repository_format = "sha1"
    local_settings: dict[str, str] = {}
    total = 0
    for source in sources:
        if source.is_relative_to(worktree):
            raise WorktreeLifecycleError("recovery Git configuration inside the worktree is unsupported")
        raw = _recovery_optional_metadata(source, RECOVERY_MAX_GIT_BYTES, guard=guard, exclude=excluded)
        if raw is not None:
            total += len(raw)
            if total > RECOVERY_MAX_GIT_BYTES:
                raise WorktreeLifecycleError("recovery Git configuration exceeds its byte bound")
            parsed = parse(raw)
            settings.update(parsed)
            if source == repository_config:
                local_settings.update(parsed)
                # Repository format extensions are defined by the common
                # repository config, independently of global precedence.
                version = parsed.get("core.repositoryformatversion")
                if version not in {None, "0", "1"}:
                    raise WorktreeLifecycleError("recovery Git repository format version is unsupported")
                if version is not None:
                    enabled = parsed.get("extensions.worktreeconfig", "false").lower()
                    if version == "1":
                        repository_format = parsed.get("extensions.objectformat", "sha1").lower()
                    elif "extensions.objectformat" in parsed:
                        raise WorktreeLifecycleError("recovery Git repository object format needs version 1")
                    supported = {"extensions.worktreeconfig", "extensions.objectformat"}
                    if any(key.startswith("extensions.") and key not in supported for key in parsed):
                        raise WorktreeLifecycleError("recovery Git repository format extension is unsupported")
    if repository_format != ("sha1" if object_length == 40 else "sha256"):
        raise WorktreeLifecycleError("recovery Git repository object format differs from the selected HEAD")
    if enabled not in {"true", "false", "yes", "no", "on", "off", "1", "0"}:
        raise WorktreeLifecycleError("recovery Git worktree configuration is unsupported")
    if enabled in {"true", "yes", "on", "1"}:
        raw = _recovery_optional_metadata(
            gitdir / "config.worktree", RECOVERY_MAX_GIT_BYTES, guard=guard, exclude=excluded
        )
        if raw is not None:
            if total + len(raw) > RECOVERY_MAX_GIT_BYTES:
                raise WorktreeLifecycleError("recovery Git configuration exceeds its byte bound")
            parsed = parse(raw)
            settings.update(parsed)
            local_settings.update(parsed)
    if ("core.worktree" in local_settings
            or local_settings.get("core.bare", "false").lower() not in {"false", "no", "off", "0"}):
        raise WorktreeLifecycleError("recovery redirected or bare Git worktree configuration is unsupported")
    return settings


def _recovery_control_policy(worktree: Path, common: Path, settings: dict[str, str],
                             indexed: dict[str, tuple[int, str]],
                             root_info: os.stat_result | None, root_fd: int,
                             guard: _RecoveryPolicyGuard) -> tuple[tuple[bytes, ...], bytes | None, str]:
    # Do not open a per-directory rule file whose inclusion has not already
    # been established. Nested and untracked rule files need a richer policy
    # model and are explicitly unsupported.
    home = Path(os.environ.get("HOME", ""))
    default = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config"))) / "git" / "ignore"
    configured = settings.get("core.excludesfile")
    global_path = default
    if configured is not None:
        expanded = os.fspath(home) + configured[1:] if configured.startswith("~/") else configured
        if not expanded.startswith("/"):
            raise WorktreeLifecycleError("recovery requires an absolute configured excludes file")
        if expanded.rsplit("/", 1)[-1] in {"", "."} or ".." in expanded.split("/"):
            raise WorktreeLifecycleError("recovery excludes file has unsupported path components")
        global_path = Path(expanded)
    if global_path.is_relative_to(worktree) or common.is_relative_to(worktree):
        raise WorktreeLifecycleError("recovery ignore policy inside the worktree is unsupported")
    excluded = (os.fstat(root_fd),)
    if configured is not None and _RECOVERY_SNAPSHOT.get() is not None:
        global_rules = _recovery_metadata(global_path, RECOVERY_MAX_GIT_BYTES, guard=guard, exclude=excluded)
    else:
        global_rules = _recovery_optional_metadata(
            global_path, RECOVERY_MAX_GIT_BYTES, guard=guard, exclude=excluded
        ) or b""
    local_rules = _recovery_optional_metadata(
        common / "info" / "exclude", RECOVERY_MAX_GIT_BYTES, guard=guard, exclude=excluded
    ) or b""
    root_rules = None
    guard.remember_root(root_fd, ".gitignore", _recovery_file_identity(root_info) if root_info is not None else None)
    if ".gitignore" in indexed and root_info is not None:
        guard.verify()
        fd = os.open(".gitignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=root_fd)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            _recovery_same_filesystem(before)
            if (_recovery_file_identity(root_info) != _recovery_file_identity(before)
                    or before.st_size > RECOVERY_MAX_GIT_BYTES):
                raise WorktreeLifecycleError("recovery ignore policy is changed or oversized")
            root_rules = handle.read(RECOVERY_MAX_GIT_BYTES + 1)
            after = os.fstat(handle.fileno())
            if (len(root_rules) != before.st_size
                    or _recovery_file_identity(before) != _recovery_file_identity(after)):
                raise WorktreeLifecycleError("recovery ignore policy changed during observation")
            guard.remember_root(root_fd, ".gitignore", _recovery_file_identity(after))
    policy = (global_rules, local_rules, root_rules or b"")
    if sum(map(len, policy)) > RECOVERY_MAX_GIT_BYTES:
        raise WorktreeLifecycleError("recovery ignore policy exceeds its byte bound")
    digest = hashlib.new("sha256", usedforsecurity=False)
    for rules in policy:
        digest.update(struct.pack(">Q", len(rules)))
        digest.update(rules)
    digest.update(json.dumps(settings, sort_keys=True).encode())
    return policy, root_rules, digest.hexdigest()


def _recovery_scan_policy_files(
    root_fd: int, indexed: dict[str, tuple[int, str]]
) -> tuple[dict[str, tuple[int, ...]], set[str]]:
    """Find unsupported rule files by metadata only, without opening any file content."""
    root_fd = os.dup(root_fd)
    try:
        root_device = os.fstat(root_fd).st_dev
        pending = [""]
        directories: dict[str, tuple[int, ...]] = {}
        paths: set[str] = set()
        count = 0
        path_bytes = 0
        while pending:
            current = pending.pop()
            if current:
                with _recovery_parent(root_fd, current) as (parent_fd, leaf):
                    fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 dir_fd=parent_fd)
            else:
                fd = os.dup(root_fd)
            try:
                before = os.fstat(fd)
                if before.st_dev != root_device:
                    raise WorktreeLifecycleError("recovery discovery crossed a filesystem boundary")
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if not current and entry.name == ".git":
                            continue
                        name = f"{current}/{entry.name}" if current else entry.name
                        count += 1
                        path_bytes += len(os.fsencode(name)) + 1
                        if count > RECOVERY_MAX_DISCOVERY_ENTRIES or path_bytes > RECOVERY_MAX_GIT_BYTES:
                            raise WorktreeLifecycleError("recovery policy discovery exceeds its bound")
                        paths.add(name)
                        if entry.name.casefold() == ".git":
                            raise WorktreeLifecycleError("recovery nested repository is unsupported")
                        if (entry.name.casefold() == ".gitignore"
                                and (current or name != ".gitignore" or name not in indexed)):
                            raise WorktreeLifecycleError("recovery nested or untracked ignore policy is unsupported")
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(name)
                if _recovery_file_identity(before) != _recovery_file_identity(os.fstat(fd)):
                    raise WorktreeLifecycleError("recovery policy discovery changed during observation")
                directories[current] = _recovery_file_identity(before)
            finally:
                os.close(fd)
    except OSError as exc:
        raise WorktreeLifecycleError("recovery policy discovery is unavailable or unsupported") from exc
    finally:
        os.close(root_fd)
    return directories, paths


def _recovery_candidate(worktree: Path, expected_head: str) -> dict[str, Any]:
    try:
        root_fd = _recovery_directory(worktree)
    except OSError as exc:
        raise WorktreeLifecycleError("recovery worktree is unavailable") from exc
    try:
        result = _recovery_candidate_opened(worktree, expected_head, root_fd)
        check_fd = _recovery_directory(worktree)
        try:
            before, after = os.fstat(root_fd), os.fstat(check_fd)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise WorktreeLifecycleError("recovery worktree identity changed")
        finally:
            os.close(check_fd)
        return result
    except OSError as exc:
        raise WorktreeLifecycleError("recovery worktree is unavailable or changed") from exc
    finally:
        os.close(root_fd)


def _recovery_path(raw: bytes) -> str:
    name = os.fsdecode(raw)
    if any(part in {"", ".", ".."} or part.casefold() == ".git" for part in name.split("/")):
        raise WorktreeLifecycleError("recovery Git inventory contains an ambiguous path")
    return name


def _recovery_object_metadata(
    git: Callable[..., bytes], oids: set[str], kind: bytes,
) -> dict[str, tuple[int, str]]:
    if not oids:
        return {}
    names = sorted(oids)
    output = git(
        "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize) %(deltabase)",
        input_data="".join(name + "\n" for name in names).encode("ascii"),
    )
    rows = output.splitlines()
    if len(rows) != len(names):
        raise WorktreeLifecycleError("recovery Git object metadata is malformed")
    metadata: dict[str, tuple[int, str]] = {}
    for oid, row in zip(names, rows, strict=True):
        fields = row.split(b" ")
        if (len(fields) != 4 or fields[:2] != [oid.encode("ascii"), kind]
                or not re.fullmatch(rb"[0-9]{1,20}", fields[2])
                or not re.fullmatch(rb"[0-9a-f]{%d}" % len(oid), fields[3])):
            raise WorktreeLifecycleError("recovery Git object is missing or has the wrong type")
        base = fields[3].decode("ascii")
        metadata[oid] = (int(fields[2]), "" if base == "0" * len(oid) else base)
    return metadata


def _recovery_object_sizes(
    git: Callable[..., bytes], oids: set[str], kind: bytes, remaining: int,
) -> tuple[dict[str, int], int]:
    # Charge known logical bases. Git separately caps its physical pack
    # allocations and the caller bounds each Git invocation's duration.
    metadata = _recovery_object_metadata(git, oids, kind)
    pending = {base for _, base in metadata.values() if base and base not in metadata}
    for _ in range(128):
        if not pending:
            break
        if len(metadata) + len(pending) > RECOVERY_MAX_DISCOVERY_ENTRIES:
            raise WorktreeLifecycleError("recovery Git object delta metadata exceeds its bound")
        bases = _recovery_object_metadata(git, pending, kind)
        metadata.update(bases)
        pending = {base for _, base in bases.values() if base and base not in metadata}
    if pending:
        raise WorktreeLifecycleError("recovery Git object delta metadata exceeds its depth bound")

    sizes = {oid: metadata[oid][0] for oid in sorted(oids)}
    for oid in sizes:
        seen: set[str] = set()
        # A logical ID can recur when separate packs contain different valid
        # representations. Each real pack chain follows physical offsets.
        while oid and oid not in seen:
            seen.add(oid)
            size, oid = metadata[oid]
            remaining -= size
            if remaining < 0:
                raise WorktreeLifecycleError("recovery Git commit or tree exceeds its byte bound")
    return sizes, remaining


def _recovery_object_contents(
    git: Callable[..., bytes], sizes: dict[str, int], kind: bytes,
) -> Iterator[tuple[str, bytes]]:
    output = git("cat-file", "--batch", input_data="".join(oid + "\n" for oid in sizes).encode("ascii"))
    offset = 0
    for oid, size in sizes.items():
        header = f"{oid} {kind.decode('ascii')} {size}\n".encode("ascii")
        end = offset + len(header) + size
        if not output.startswith(header, offset) or output[end:end + 1] != b"\n":
            raise WorktreeLifecycleError("recovery Git object contents differ from bounded metadata")
        data = output[offset + len(header):end]
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", usedforsecurity=False)
        digest.update(kind + b" " + str(size).encode("ascii") + b"\0")
        digest.update(data)
        if digest.hexdigest() != oid:
            raise WorktreeLifecycleError("recovery Git object content does not match its ID")
        yield oid, data
        offset = end + 1
    if offset != len(output):
        raise WorktreeLifecycleError("recovery Git object metadata is malformed")


def _recovery_committed_inventory(
    git: Callable[..., bytes], head: str, indexed: dict[str, tuple[int, str]],
) -> dict[str, tuple[int, str]]:
    commit_size, remaining = _recovery_object_sizes(git, {head}, b"commit", RECOVERY_MAX_GIT_BYTES)
    [(_commit_oid, commit)] = _recovery_object_contents(git, commit_size, b"commit")
    root = re.fullmatch(rb"tree ([0-9a-f]{%d})" % len(head), commit.partition(b"\n")[0])
    if root is None:
        raise WorktreeLifecycleError("recovery Git commit tree pointer is malformed")

    pending = [("", root[1].decode("ascii"))]
    files: dict[str, tuple[int, str]] = {}
    paths: set[str] = set()
    path_bytes = 0
    oid_bytes = len(head) // 2
    while pending:
        sizes, remaining = _recovery_object_sizes(git, {oid for _, oid in pending}, b"tree", remaining)
        trees = dict(_recovery_object_contents(git, sizes, b"tree"))
        children = []
        for parent, tree_oid in pending:
            tree = trees[tree_oid]
            offset = 0
            while offset < len(tree):
                space = tree.find(b" ", offset, offset + 7)
                end = tree.find(b"\0", space + 1) if space >= 0 else -1
                if end < 0 or end + 1 + oid_bytes > len(tree):
                    raise WorktreeLifecycleError("recovery Git tree entry is malformed")
                mode, leaf = tree[offset:space], tree[space + 1:end]
                if b"/" in leaf or mode not in {b"40000", b"100644", b"100755"}:
                    raise WorktreeLifecycleError("recovery Git tree entry is unsupported")
                name = parent + _recovery_path(leaf)
                oid = tree[end + 1:end + 1 + oid_bytes].hex()
                offset = end + 1 + oid_bytes
                path_bytes += len(os.fsencode(name)) + 1
                if (name in paths or len(paths) >= RECOVERY_MAX_DISCOVERY_ENTRIES
                        or path_bytes > RECOVERY_MAX_GIT_BYTES):
                    raise WorktreeLifecycleError("recovery Git tree paths are ambiguous or exceed their bound")
                paths.add(name)
                if mode == b"40000":
                    children.append((name + "/", oid))
                else:
                    files[name] = (int(mode, 8), oid)
                    if len(files) > RECOVERY_MAX_FILES:
                        raise WorktreeLifecycleError("recovery candidate exceeds its file bound")
        pending = children

    if len(indexed.keys() | files.keys()) > RECOVERY_MAX_FILES:
        raise WorktreeLifecycleError("recovery candidate exceeds its file bound")
    _recovery_object_metadata(git, {oid for _, oid in (*indexed.values(), *files.values())}, b"blob")
    return files


def _recovery_candidate_opened(worktree: Path, expected_head: str, anchor_fd: int) -> dict[str, Any]:
    guard = _RecoveryPolicyGuard()
    gitdir, common = _recovery_gitdirs(worktree)
    dotgit = os.stat(".git", dir_fd=anchor_fd, follow_symlinks=False)
    guard.remember_root(anchor_fd, ".git", _recovery_file_identity(dotgit))
    guard.remember_current(gitdir / "commondir")
    if _recovery_gitdirs(worktree) != (gitdir, common):
        raise WorktreeLifecycleError("recovery worktree identity changed")
    if common.is_relative_to(worktree):
        raise WorktreeLifecycleError("recovery Git directory inside the worktree is unsupported")
    # Choosing the default temp directory would probe caller-controlled
    # TMPDIR by writing a trial file before the location can be rejected.
    scratch = Path("/private/tmp") if sys.platform == "darwin" else Path("/tmp")
    if scratch.is_relative_to(worktree) or scratch.is_relative_to(common.parent):
        raise WorktreeLifecycleError("recovery temporary directory inside the repository is unsupported")
    repository_fd = _recovery_directory(common.parent)
    try:
        excluded = (os.fstat(anchor_fd), os.fstat(repository_fd))
        try:
            os.close(_recovery_directory(scratch, exclude=excluded))
        except FileNotFoundError:
            pass  # The host's fixed temporary directory need not be present in the snapshot.
    finally:
        os.close(repository_fd)
    _recovery_refuse_existing(common / "objects" / "info" / "alternates", guard)
    _recovery_refuse_existing(common / "objects" / "info" / "http-alternates", guard)
    head = _recovery_head(gitdir, common, expected_head, guard)
    index = _recovery_metadata(gitdir / "index", RECOVERY_MAX_GIT_BYTES, guard=guard)
    indexed = _recovery_index(index, len(head))
    check_fd = _recovery_directory(worktree)
    try:
        anchor = os.fstat(anchor_fd)
        current = os.fstat(check_fd)
        if (anchor.st_dev, anchor.st_ino) != (current.st_dev, current.st_ino):
            raise WorktreeLifecycleError("recovery worktree identity changed")
    finally:
        os.close(check_fd)

    def rows(data: bytes) -> list[bytes]:
        if data and not data.endswith(b"\0"):
            raise WorktreeLifecycleError("recovery Git inventory is malformed")
        result = data.split(b"\0")[:-1]
        if any(not row for row in result):
            raise WorktreeLifecycleError("recovery Git inventory is malformed")
        return result

    try:
        with (tempfile.TemporaryDirectory(prefix="recovery-git-", dir=scratch) as temporary,
              tempfile.TemporaryFile(dir=scratch) as snapshot):
            sandbox = Path(temporary)
            (sandbox / "objects").mkdir()
            (sandbox / "refs").mkdir()
            (sandbox / "HEAD").write_text("ref: refs/heads/recovery\n")
            base_config = "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
            if len(head) == 64:
                base_config = "[core]\n\trepositoryformatversion = 1\n\tbare = false\n[extensions]\n\tobjectformat = sha256\n"
            (sandbox / "config").write_text(base_config)
            settings = _recovery_config(worktree, gitdir, common, sandbox, anchor_fd, guard, len(head))
            for key in ("core.ignorecase", "core.precomposeunicode"):
                if key in settings:
                    value = settings[key].lower()
                    if value not in {"true", "false", "yes", "no", "on", "off", "1", "0"}:
                        raise WorktreeLifecycleError("recovery Git configuration is unsupported")
                    with (sandbox / "config").open("a") as handle:
                        handle.write(f"[core]\n\t{key.split('.')[1]} = {value}\n")
            snapshot.write(index)
            snapshot.flush()
            kwargs = {"gitdir": sandbox, "index_fd": snapshot.fileno(),
                      "worktree_fd": anchor_fd}
            # Use "." at the opened object directory. Git cannot reinterpret
            # a mountpoint pathname while resolving this tree.
            with _recovery_objects(common) as objects_fd:
                def object_git(*args: str, input_data: bytes) -> bytes:
                    return _recovery_git(
                        worktree, *args, gitdir=sandbox, objects=Path("."),
                        worktree_fd=objects_fd, bare=True, input_data=input_data,
                    )

                committed = _recovery_committed_inventory(object_git, head, indexed)
            # Tracked paths are known candidates. Bound and validate their full
            # physical vector before reading the tracked root policy file.
            root_fd = os.dup(anchor_fd)
            try:
                device = os.fstat(root_fd).st_dev
                known_bytes = 0
                root_info = None
                for name in indexed:
                    try:
                        with _recovery_parent(root_fd, name) as (parent_fd, leaf):
                            info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device:
                            raise WorktreeLifecycleError("recovery candidate contains an unsupported input")
                        known_bytes += info.st_size
                        if known_bytes > RECOVERY_MAX_CONTENT_BYTES:
                            raise WorktreeLifecycleError("recovery candidate exceeds its aggregate byte bound")
                        if name == ".gitignore":
                            root_info = info
                    except FileNotFoundError:
                        pass
            finally:
                os.close(root_fd)
            discovery = _recovery_scan_policy_files(anchor_fd, indexed)
            directories, discovered_paths = discovery
            policy, root_rules, policy_sha256 = _recovery_control_policy(
                worktree, common, settings, indexed, root_info, anchor_fd, guard)
            # Separate inputs retain Git's per-file parsing (including BOMs)
            # and ordered precedence without reopening original rules.
            with ExitStack() as stack:
                policy_fds = []
                for rules in policy:
                    stream = stack.enter_context(tempfile.TemporaryFile(dir=scratch))
                    stream.write(rules)
                    stream.seek(0)
                    policy_fds.append(stream.fileno())
                untracked_rows = rows(_recovery_git(
                    worktree, "ls-files", "--others", "-z",
                    *(f"--exclude-from=/dev/fd/{fd}" for fd in policy_fds),
                    objects=sandbox / "objects", policy_fds=tuple(policy_fds), **kwargs,
                ))
    except OSError as exc:
        raise WorktreeLifecycleError("recovery candidate input is unavailable or unsupported") from exc
    untracked = {_recovery_path(row) for row in untracked_rows}
    if len(untracked) != len(untracked_rows) or untracked & indexed.keys():
        raise WorktreeLifecycleError("recovery Git inventory contains duplicate entries")
    if any(name == ".gitignore" or name.endswith("/.gitignore") for name in untracked):
        raise WorktreeLifecycleError("recovery ignore policy changed during discovery")
    names = sorted(indexed.keys() | untracked)
    if len(set(names) | committed.keys()) > RECOVERY_MAX_FILES:
        raise WorktreeLifecycleError("recovery candidate exceeds its file bound")

    physical: dict[str, dict[str, Any]] = {}
    raw_blobs: dict[str, tuple[int, str] | None] = {}
    try:
        with ExitStack() as stack:
            root_fd = os.dup(anchor_fd)
            stack.callback(os.close, root_fd)
            root_device = os.fstat(root_fd).st_dev
            declared: dict[str, os.stat_result | None] = {}
            total = 0
            # Declare the ENTIRE raw-byte walk before reading the first blob. Do not
            # trust Git's stat cache to omit allegedly unchanged physical tracked files.
            for name in names:
                try:
                    with _recovery_parent(root_fd, name, directories=directories) as (parent_fd, leaf):
                        info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    if name not in discovered_paths:
                        raise WorktreeLifecycleError("recovery candidate path spelling is ambiguous")
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or info.st_dev != root_device):
                        raise WorktreeLifecycleError("recovery candidate contains an unsupported input")
                    total += info.st_size
                    if total > RECOVERY_MAX_CONTENT_BYTES:
                        raise WorktreeLifecycleError("recovery candidate exceeds its aggregate byte bound")
                    declared[name] = info
                except FileNotFoundError:
                    if name not in indexed:
                        raise WorktreeLifecycleError("recovery candidate input disappeared")
                    declared[name] = None
            current_root_policy = declared.get(".gitignore")
            if ".gitignore" in indexed and (
                (current_root_policy is None) != (root_info is None)
                or (current_root_policy is not None and root_info is not None
                    and _recovery_file_identity(current_root_policy) != _recovery_file_identity(root_info))
            ):
                raise WorktreeLifecycleError("recovery ignore policy changed before content observation")
            # Recheck policy-file presence after selection and before opening
            # candidate content; discovery uses directory metadata only.
            if _recovery_scan_policy_files(anchor_fd, indexed) != discovery:
                raise WorktreeLifecycleError("recovery policy changed in the worktree directories")
            guard.verify()
            for name, before in declared.items():
                if before is None:
                    physical[name] = {"path": name, "worktree": "absent"}
                    raw_blobs[name] = None
                    continue
                if name == ".gitignore" and root_rules is not None:
                    guard.verify()
                    with _recovery_parent(root_fd, name, directories=directories):
                        pass
                    if root_info is None or _recovery_file_identity(root_info) != _recovery_file_identity(before):
                        raise WorktreeLifecycleError("recovery ignore policy changed before content observation")
                    digest = hashlib.sha256(root_rules).hexdigest()
                    blob = hashlib.new("sha1" if len(head) == 40 else "sha256", usedforsecurity=False)
                    blob.update(b"blob " + str(len(root_rules)).encode() + b"\0" + root_rules)
                    physical[name] = {"path": name, "size": len(root_rules),
                                      "mode": stat.S_IMODE(before.st_mode), "sha256": digest}
                    raw_blobs[name] = (0o100755 if before.st_mode & stat.S_IXUSR else 0o100644, blob.hexdigest())
                    continue
                guard.verify()
                with _recovery_parent(root_fd, name, directories=directories) as (parent_fd, leaf):
                    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                 dir_fd=parent_fd)
                # Only one content FD is held, regardless of the declared path count.
                with os.fdopen(fd, "rb") as handle:
                    if _recovery_file_identity(os.fstat(handle.fileno())) != _recovery_file_identity(before):
                        raise WorktreeLifecycleError("recovery candidate input changed before reading")
                    guard.verify()
                    digest = hashlib.sha256()
                    blob = hashlib.new("sha1" if len(head) == 40 else "sha256", usedforsecurity=False)
                    blob.update(b"blob " + str(before.st_size).encode() + b"\0")
                    count = 0
                    while True:
                        guard.verify()
                        with _recovery_parent(root_fd, name, directories=directories):
                            pass
                        chunk = handle.read(min(65536, before.st_size + 1 - count))
                        guard.verify()
                        with _recovery_parent(root_fd, name, directories=directories):
                            pass
                        if not chunk:
                            break
                        count += len(chunk)
                        if count > before.st_size:
                            raise WorktreeLifecycleError("recovery candidate input grew during observation")
                        digest.update(chunk)
                        blob.update(chunk)
                    after = os.fstat(handle.fileno())
                    if count != before.st_size or _recovery_file_identity(before) != _recovery_file_identity(after):
                        raise WorktreeLifecycleError("recovery candidate input changed during observation")
                physical[name] = {"path": name, "size": count,
                                  "mode": stat.S_IMODE(before.st_mode), "sha256": digest.hexdigest()}
                raw_blobs[name] = (0o100755 if before.st_mode & stat.S_IXUSR else 0o100644, blob.hexdigest())
            guard.verify()
            if _recovery_scan_policy_files(anchor_fd, indexed) != discovery:
                raise WorktreeLifecycleError("recovery policy changed in the worktree directories")
    except OSError as exc:
        raise WorktreeLifecycleError("recovery candidate input is unavailable or unsupported") from exc
    entries = []
    for name in sorted(committed.keys() | indexed.keys() | untracked):
        if name in untracked:
            if name in committed:
                entries.append({"status": "D ", "path": name, "worktree": "not-in-index"})
            entries.append({"status": "??", **physical[name]})
            continue
        staged = ("D" if name not in indexed else "A" if name not in committed else
                  "M" if indexed[name] != committed[name] else " ")
        working = (" " if name not in indexed else "D" if raw_blobs[name] is None else
                   "M" if raw_blobs[name] != indexed[name] else " ")
        code = staged + working
        if code != "  ":
            entries.append({"status": code, **physical.get(name, {"path": name, "worktree": "not-in-index"})})
    return {"head": head, "index_sha256": hashlib.sha256(index).hexdigest(),
            "index_flags_sha256": hashlib.sha256(index).hexdigest(),
            "ignore_policy_sha256": policy_sha256,
            "ignore_policy_scope": "immutable-snapshot",
            "policy_sources_sha256": guard.digest(),
            "directory_observation_sha256": hashlib.sha256(json.dumps(directories, sort_keys=True).encode()).hexdigest(),
            "raw_worktree_sha256": hashlib.sha256(json.dumps(physical, sort_keys=True).encode()).hexdigest(),
            "observed_files": len(names), "declared_bytes": total,
            "clean": not entries, "files": entries}


def recovery_report(cwd: Path, *, worktree: Path, owner: str, branch: str, generation: str,
                    expected_head: str, snapshot_root: Path) -> dict[str, Any]:
    """Observe a registered candidate inside an already-mounted immutable snapshot."""
    if (not worktree.is_absolute() or ".." in worktree.parts or not owner.strip()
            or not branch or not _valid_generation(generation)
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", expected_head)):
        raise WorktreeLifecycleError("exact recovery target selectors are required")
    try:
        mount_fd = _recovery_directory(snapshot_root)
        try:
            snapshot_identity = _recovery_snapshot_identity(mount_fd, snapshot_root)
            token = _RECOVERY_SNAPSHOT.set(_RecoverySnapshot(
                mount_fd, os.fstat(mount_fd).st_dev, snapshot_root, snapshot_identity
            ))
            try:
                target = dict(owner=owner, branch=branch, generation=generation)
                before, registry_before = _recovery_target(cwd, worktree, **target)
                candidate = _recovery_candidate(worktree, expected_head)
                repeated = _recovery_candidate(worktree, expected_head)
                after, registry_after = _recovery_target(cwd, worktree, **target)
                if registry_before != registry_after or before != after or candidate != repeated:
                    raise WorktreeLifecycleError("recovery candidate or registration changed; no report accepted")
            finally:
                _RECOVERY_SNAPSHOT.reset(token)
            if _recovery_snapshot_identity(mount_fd, snapshot_root) != snapshot_identity:
                raise WorktreeLifecycleError("recovery snapshot identity changed; no report accepted")
        finally:
            os.close(mount_fd)
    except OSError as exc:
        raise WorktreeLifecycleError("recovery snapshot or its inventory is unavailable") from exc
    except (UnicodeError, ValueError, TypeError) as exc:
        raise WorktreeLifecycleError("recovery observation is malformed") from exc
    # Never emit arbitrary registry fields or nested historical payloads as report content.
    registration = {key: before[key] for key in (
        "path", "owner", "branch", "generation", "status", "registered_at", "heartbeat_at",
        "expires_at", "authority_since", "registration_epoch") if key in before}
    binding = {"snapshot_sha256": snapshot_identity, "registration": registration,
               "registration_sha256": hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest(),
               "registry_sha256": hashlib.sha256(registry_before).hexdigest(),
               "candidate": candidate}
    return {"ok": True, "mode": "recovery-report", "authority": "observation-only",
            "ownership_transferred": False, "writer_absence": "not-proven", "process_closure": "unknown",
            "preservation_backup": False, **binding,
            "candidate_sha256": hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()}


def _canonical(path: Path) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _same_worktree_path_identity(left: Path | str, right: Path | str) -> bool:
    """Conservatively match filesystem path aliases used by lifecycle policy."""

    return bool(
        git_hygiene._path_identities(str(left))
        & git_hygiene._path_identities(str(right))
    )


def _default_registry_path(cwd: Path) -> Path:
    raw = git_hygiene.run_git(["rev-parse", "--git-common-dir"], cwd)
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = cwd / common_dir
    return common_dir.resolve(strict=False) / "agent-worktrees.json"


def _worktree_identity(cwd: Path, worktree: Path) -> tuple[Path, str]:
    target = _canonical(worktree)
    entries = git_hygiene._parse_worktrees(
        git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
    )
    if not entries:
        raise WorktreeLifecycleError("git reported no worktrees")
    root = _canonical(Path(entries[0]["worktree"]))
    for entry in entries:
        path = entry.get("worktree")
        if path is None or _canonical(Path(path)) != target:
            continue
        branch = entry.get("branch", "").removeprefix("refs/heads/")
        if not branch:
            raise WorktreeLifecycleError("detached worktrees cannot be registered")
        if target == root:
            raise WorktreeLifecycleError(
                "the shared root checkout cannot be registered as an agent worktree"
            )
        return target, branch
    raise WorktreeLifecycleError("worktree is not registered with git")


def _empty_registry() -> dict[str, Any]:
    return {"schema": REGISTRY_SCHEMA, "worktrees": {}}


def _read_registry(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty_registry()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise WorktreeLifecycleError("worktree lifecycle registry is invalid") from exc
    if payload.get("schema") != REGISTRY_SCHEMA or not isinstance(
        payload.get("worktrees"), dict
    ):
        raise WorktreeLifecycleError("worktree lifecycle registry is invalid")
    return payload


def _write_registry(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _valid_generation(value: object) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        return uuid.UUID(hex=value).hex == value
    except ValueError:
        return False


def _worktree_generation(cwd: Path, worktree: Path, *, create: bool) -> str:
    raw = git_hygiene.run_git(
        ["-C", str(worktree), "rev-parse", "--git-path", GENERATION_MARKER],
        cwd,
    )
    marker = Path(raw)
    if not marker.is_absolute():
        marker = worktree / marker
    marker = marker.resolve(strict=False)
    if marker.exists():
        generation = marker.read_text(encoding="utf-8").strip()
        if not _valid_generation(generation):
            raise WorktreeLifecycleError("worktree generation marker is invalid")
        return generation
    if not create:
        raise WorktreeLifecycleError("worktree generation marker is missing")

    # Creation must stay outside the shared lifecycle-registry lock, but it
    # still needs a per-checkout serialization boundary. Otherwise concurrent
    # fresh registrations or legacy migrations can each create a generation,
    # and the losing registry writer can replace the marker after the winner
    # commits, leaving the durable registry immediately inconsistent with the
    # live checkout.
    marker.parent.mkdir(parents=True, exist_ok=True)
    lock_path = marker.with_name(f"{marker.name}.lock")
    lock_descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.fchmod(lock_descriptor, 0o600)
    with os.fdopen(lock_descriptor, "a+b", closefd=True) as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            if marker.exists():
                generation = marker.read_text(encoding="utf-8").strip()
                if not _valid_generation(generation):
                    raise WorktreeLifecycleError(
                        "worktree generation marker is invalid"
                    )
                return generation

            generation = uuid.uuid4().hex
            descriptor, temporary_name = tempfile.mkstemp(
                dir=marker.parent,
                prefix=f".{marker.name}.",
            )
            temporary = Path(temporary_name)
            try:
                with os.fdopen(
                    descriptor, "w", encoding="utf-8", closefd=True
                ) as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(f"{generation}\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, marker)
                _fsync_directory(marker.parent)
            finally:
                temporary.unlink(missing_ok=True)
            return generation
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _registry_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "a+b", closefd=True) as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _locked_existing_registry(path: Path, *, shared: bool = False) -> Iterator[Callable[[Path], dict[str, Any]]]:
    """Lock the existing registry name and read its exact non-symlink inode."""
    lock_path = path.with_suffix(path.suffix + ".lock")
    try:
        lock_fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            lock_identity = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_identity.st_mode):
                raise WorktreeLifecycleError("registry lock is not a regular file")
            fcntl.flock(lock_fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            registry_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                identity = os.fstat(registry_fd)
                if not stat.S_ISREG(identity.st_mode):
                    raise WorktreeLifecycleError("registry is not a regular file")
                def read_registry(requested: Path) -> dict[str, Any]:
                    if requested != path:
                        raise WorktreeLifecycleError("registry path changed")
                    lock_name = os.stat(lock_path, follow_symlinks=False)
                    name = os.stat(path, follow_symlinks=False)
                    current = os.fstat(registry_fd)
                    if (not stat.S_ISREG(lock_name.st_mode)
                            or (lock_name.st_dev, lock_name.st_ino) != (lock_identity.st_dev, lock_identity.st_ino)
                            or not stat.S_ISREG(name.st_mode) or not stat.S_ISREG(current.st_mode)
                            or (name.st_dev, name.st_ino) != (identity.st_dev, identity.st_ino)
                            or (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)):
                        raise WorktreeLifecycleError("registry identity changed")
                    os.lseek(registry_fd, 0, os.SEEK_SET)
                    chunks = []
                    while chunk := os.read(registry_fd, 65536):
                        chunks.append(chunk)
                    payload = json.loads(b"".join(chunks))
                    if (not isinstance(payload, dict) or payload.get("schema") != REGISTRY_SCHEMA
                            or not isinstance(payload.get("worktrees"), dict)):
                        raise WorktreeLifecycleError("worktree lifecycle registry is invalid")
                    return payload
                yield read_registry
            finally:
                os.close(registry_fd)
        finally:
            os.close(lock_fd)
    except (OSError, json.JSONDecodeError) as exc:
        raise WorktreeLifecycleError("existing registry or lock is unavailable or changed") from exc


@contextmanager
def _locked_operator_registry(path: Path) -> Iterator[dict[str, Any]]:
    """Compare-and-write through the exact existing registry and its lock."""
    with _locked_existing_registry(path) as read_registry:
        original = read_registry(path)
        payload = json.loads(json.dumps(original))
        yield payload
        if read_registry(path) != original:
            raise WorktreeLifecycleError("worktree registry changed before operator write")
        _write_registry(path, payload)


@contextmanager
def _locked_registry(path: Path) -> Iterator[dict[str, Any]]:
    with _registry_lock(path):
        payload = _read_registry(path)
        yield payload
        _write_registry(path, payload)


def _lifecycle_records(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(key): dict(value)
        for key, value in payload["worktrees"].items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def _locked_lifecycle_snapshot(path: Path) -> dict[str, dict[str, Any]]:
    with _registry_lock(path):
        return _lifecycle_records(_read_registry(path))


def _mark_generation_removed(record: dict[str, Any], *, removed_at: float) -> None:
    record["status"] = "removed"
    record["removed_at"] = removed_at
    record.pop("removal_pending_at", None)
    record.pop("removal_pending_from_status", None)


def _carried_prior_bindings(
    existing: Any,
    *,
    new_branch: str | None,
    timestamp: float,
) -> list[dict[str, Any]]:
    """Path->branch bindings this path held before the incoming registration.

    The registry is keyed by path, so re-registering a path replaces whatever
    record it held — including a removal tombstone. Dropping that record would
    strip the former branch's ``worktree:<path>`` lease authority and let cleanup
    reclassify it as an ordinary local branch, which is exactly the guarantee
    `git_hygiene._lifecycle_worktree_paths_for_branch` depends on. Carrying the
    displaced binding forward keeps that association durable across path reuse.

    Bindings are deduplicated by branch, most-recent-first, and bounded by
    ``MAX_PRIOR_BINDINGS`` so a heavily reused path cannot grow the registry
    without limit.
    """
    if not isinstance(existing, dict):
        return []
    carried: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(branch: object, removed_at: object) -> None:
        if not isinstance(branch, str) or not branch or branch == new_branch:
            return
        if branch in seen:
            return
        seen.add(branch)
        stamp = removed_at if isinstance(removed_at, (int, float)) else timestamp
        if isinstance(stamp, bool) or not math.isfinite(stamp):
            stamp = timestamp
        carried.append({"branch": branch, "removed_at": float(stamp)})

    _append(existing.get("branch"), existing.get("removed_at"))
    prior = existing.get("prior_bindings")
    if isinstance(prior, list):
        for entry in prior:
            if isinstance(entry, dict):
                _append(entry.get("branch"), entry.get("removed_at"))
    return carried[:MAX_PRIOR_BINDINGS]


def _restore_pending_generation(record: dict[str, Any]) -> None:
    previous_status = record.get("removal_pending_from_status")
    if previous_status not in {"active", "released", "complete"}:
        raise WorktreeLifecycleError("pending removal lifecycle state is invalid")
    record["status"] = previous_status
    record.pop("removal_pending_at", None)
    record.pop("removal_pending_from_status", None)


def _reconcile_removed_generations(cwd: Path, path: Path) -> None:
    """Durably retire generations whose checkout vanished before tombstoning."""

    with _registry_lock(path):
        payload = _read_registry(path)
        entries = git_hygiene._parse_worktrees(
            git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
        )
        if not entries:
            raise WorktreeLifecycleError("git reported no worktrees")
        live_paths = {
            str(_canonical(Path(entry["worktree"]))): entry
            for entry in entries
            if isinstance(entry.get("worktree"), str)
        }
        removed_at = time.time()
        registry_changed = False
        for key, value in payload["worktrees"].items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            generation = value.get("generation")
            if value.get("status") != "removal_pending":
                continue
            if not _valid_generation(generation):
                continue
            if value.get("removal_pending_from_status") not in {
                "active",
                "released",
                "complete",
            }:
                continue
            live_entry = live_paths.get(str(_canonical(Path(key))))
            if live_entry is not None:
                try:
                    live_generation = _worktree_generation(
                        cwd,
                        Path(key),
                        create=False,
                    )
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    # A present checkout without a trustworthy generation marker
                    # is indeterminate and must remain preserved.
                    continue
                if live_generation == generation:
                    _restore_pending_generation(value)
                    registry_changed = True
                    continue
            _mark_generation_removed(value, removed_at=removed_at)
            registry_changed = True
        if registry_changed:
            _write_registry(path, payload)


def _bind_live_generations(
    cwd: Path,
    records: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Invalidate planning copies that do not match the current checkout generation."""

    bound = {key: dict(value) for key, value in records.items()}
    missing_preserved = [
        (key, record)
        for key, record in bound.items()
        if record.get("status") == "missing_preserved"
    ]
    if missing_preserved:
        live_entries = _live_worktree_entries(cwd)
        for key, record in missing_preserved:
            _validate_missing_preserved_binding(
                cwd,
                key,
                record,
                live_entries=live_entries,
            )
    for key, record in bound.items():
        if record.get("status") in {"removed", "missing_preserved"}:
            # A tombstone's checkout is gone by construction, so the probe below
            # always fails and is always caught. No consumer reads a tombstone's
            # generation — `_lifecycle_worktree_paths_for_branch` reads only
            # path/branch and `_worktree_lifecycle_skip_reason` rejects on
            # `status` first — and tombstones are never pruned, so probing them
            # costs one subprocess per removed worktree on every report and
            # janitor run, forever.
            # `missing_preserved` is also terminal, but its dedicated validator
            # above requires both filesystem and Git registration absence.
            continue
        generation = record.get("generation")
        if not _valid_generation(generation):
            continue
        try:
            live_generation = _worktree_generation(cwd, Path(key), create=False)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            record["generation"] = None
            continue
        if live_generation != generation:
            record["generation"] = None
    return bound


@contextmanager
def _locked_lifecycle_authority(
    cwd: Path,
    path: Path,
    targets: list[dict[str, Any]],
) -> Iterator[Callable[[], None]]:
    """Revalidate target lifecycle records and hold authority through one Git action."""

    with _registry_lock(path):
        payload = _read_registry(path)
        records = _lifecycle_records(payload)
        authorized: list[tuple[str, str, str]] = []
        for target in targets:
            worktree = target.get("path")
            branch = target.get("branch")
            if not isinstance(worktree, str) or not isinstance(branch, str):
                raise WorktreeLifecycleError("cleanup target lifecycle identity is invalid")
            canonical, live_branch = _worktree_identity(cwd, Path(worktree))
            if str(canonical) != str(_canonical(Path(worktree))) or live_branch != branch:
                raise WorktreeLifecycleError("cleanup target checkout identity changed")
            if git_hygiene._worktree_dirty(str(canonical)) is not False:
                raise WorktreeLifecycleError("cleanup target worktree is dirty or unavailable")
            live_entries = git_hygiene._parse_worktrees(
                git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
            )
            live_entry = next(
                (
                    entry
                    for entry in live_entries
                    if entry.get("worktree")
                    and _canonical(Path(entry["worktree"])) == canonical
                ),
                None,
            )
            if live_entry is None or "locked" in live_entry:
                raise WorktreeLifecycleError("cleanup target is missing or locked")
            expected_head = target.get("head")
            if (
                not isinstance(expected_head, str)
                or not expected_head
                or live_entry.get("HEAD") != expected_head
            ):
                raise WorktreeLifecycleError("cleanup target HEAD changed")
            reason = git_hygiene._worktree_lifecycle_skip_reason(
                worktree,
                branch,
                records,
                now=None,
            )
            if reason is not None:
                raise WorktreeLifecycleError(
                    f"cleanup target lifecycle authority changed: {reason}"
                )
            record = records[str(canonical)]
            assert_operator_registration_pinned(record)
            generation = record.get("generation")
            if (
                not _valid_generation(generation)
                or _worktree_generation(cwd, canonical, create=False) != generation
            ):
                raise WorktreeLifecycleError("cleanup target generation changed")
            status = record.get("status")
            if status not in {"active", "released", "complete"}:
                raise WorktreeLifecycleError("cleanup target lifecycle state changed")
            authorized.append((str(canonical), generation, status))
        pending_at = time.time()
        for canonical_path, generation, status in authorized:
            record = payload["worktrees"].get(canonical_path)
            if (
                not isinstance(record, dict)
                or record.get("generation") != generation
                or record.get("status") != status
            ):
                raise WorktreeLifecycleError(
                    "cleanup target generation changed before pending transition"
                )
            record["status"] = "removal_pending"
            record["removal_pending_from_status"] = status
            record["removal_pending_at"] = pending_at
        _write_registry(path, payload)
        command_succeeded = False

        def mark_succeeded() -> None:
            nonlocal command_succeeded
            command_succeeded = True

        try:
            yield mark_succeeded
        finally:
            removed_at = time.time()
            for canonical_path, generation, _status in authorized:
                record = payload["worktrees"].get(canonical_path)
                if (
                    not isinstance(record, dict)
                    or record.get("generation") != generation
                    or record.get("status") != "removal_pending"
                ):
                    raise WorktreeLifecycleError(
                        "cleanup target generation changed before retirement"
                    )
                if command_succeeded:
                    _mark_generation_removed(record, removed_at=removed_at)
                else:
                    _restore_pending_generation(record)
            _write_registry(path, payload)


@contextmanager
def _locked_removed_generation_branch_authority(
    cwd: Path,
    path: Path,
    *,
    worktree: str,
    branch: str,
    generation: str,
) -> Iterator[None]:
    """Hold the exact tombstone authority through its resumed branch deletion."""

    canonical = _canonical(Path(worktree))
    with _registry_lock(path):
        payload = _read_registry(path)
        record = payload["worktrees"].get(str(canonical))
        if (
            not isinstance(record, dict)
            or record.get("generation") != generation
            or record.get("branch") != branch
            or record.get("status") != "removed"
        ):
            raise WorktreeLifecycleError(
                "cleanup target removed lifecycle authority changed"
            )
        reservation = canonical / ".agent-worktree-cleanup-reservation"
        parent_created = False
        try:
            try:
                canonical.parent.mkdir(mode=0o700)
                parent_created = True
            except FileExistsError:
                pass
            canonical.mkdir(mode=0o700)
            descriptor = os.open(
                reservation,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            os.close(descriptor)
        except FileExistsError as exc:
            raise WorktreeLifecycleError("cleanup target worktree was recreated") from exc
        try:
            live_entries = git_hygiene._parse_worktrees(
                git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
            )
            if any(
                entry.get("worktree")
                and _canonical(Path(entry["worktree"])) == canonical
                for entry in live_entries
            ):
                raise WorktreeLifecycleError("cleanup target worktree was recreated")
            yield
        finally:
            try:
                reservation.unlink()
                canonical.rmdir()
            except OSError as exc:
                raise WorktreeLifecycleError(
                    "cleanup target path reservation could not be released"
                ) from exc
            if parent_created:
                try:
                    canonical.parent.rmdir()
                except OSError:
                    pass


def _assert_worktree_path_not_registered(
    cwd: Path,
    worktree: Path,
    *,
    live_entries: list[dict[str, str]] | None = None,
) -> None:
    target = _canonical(worktree)
    entries = live_entries if live_entries is not None else _live_worktree_entries(cwd)
    if any(
        isinstance(entry.get("worktree"), str)
        and _same_worktree_path_identity(entry["worktree"], target)
        for entry in entries
    ):
        raise WorktreeLifecycleError("worktree path is still registered with Git")


@contextmanager
def _reserve_absent_worktree_path(cwd: Path, worktree: Path) -> Iterator[None]:
    """Reserve an absent path so a concurrent Git worktree add cannot win."""

    target = _canonical(worktree)
    if os.path.lexists(target):
        raise WorktreeLifecycleError("worktree path was recreated")
    _assert_worktree_path_not_registered(cwd, target)

    missing_parents: list[Path] = []
    parent = target.parent
    while not os.path.lexists(parent):
        missing_parents.append(parent)
        next_parent = parent.parent
        if next_parent == parent:
            raise WorktreeLifecycleError("worktree path parent is unavailable")
        parent = next_parent

    created_parents: list[Path] = []
    reservation_identity: tuple[int, int] | None = None
    try:
        for missing_parent in reversed(missing_parents):
            try:
                missing_parent.mkdir(mode=0o700)
                created_parents.append(missing_parent)
            except FileExistsError:
                if missing_parent.is_symlink() or not missing_parent.is_dir():
                    raise WorktreeLifecycleError(
                        "worktree path parent changed during reservation"
                    )
        if _canonical(target) != target or os.path.lexists(target):
            raise WorktreeLifecycleError("worktree path was recreated")
        try:
            # Git's worktree-add path check accepts an absent candidate before
            # it creates the directory. An exclusive file at the target makes
            # that later mkdir fail even if Git passed its earlier check.
            descriptor = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError as exc:
            raise WorktreeLifecycleError("worktree path was recreated") from exc
        try:
            os.fchmod(descriptor, 0o600)
            stat_result = os.fstat(descriptor)
            reservation_identity = (stat_result.st_dev, stat_result.st_ino)
        finally:
            os.close(descriptor)
        current = os.lstat(target)
        if (
            (current.st_dev, current.st_ino) != reservation_identity
            or not stat.S_ISREG(current.st_mode)
        ):
            raise WorktreeLifecycleError(
                "missing-preserved path reservation changed during creation"
            )
        _assert_worktree_path_not_registered(cwd, target)
        yield
    finally:
        release_error: WorktreeLifecycleError | None = None
        if reservation_identity is not None:
            try:
                current = os.lstat(target)
                if (
                    (current.st_dev, current.st_ino) != reservation_identity
                    or not stat.S_ISREG(current.st_mode)
                ):
                    raise WorktreeLifecycleError(
                        "missing-preserved path reservation changed before release"
                    )
                target.unlink()
            except (OSError, WorktreeLifecycleError) as exc:
                release_error = WorktreeLifecycleError(
                    "missing-preserved path reservation could not be released"
                )
                release_error.__cause__ = exc
        for created_parent in reversed(created_parents):
            try:
                created_parent.rmdir()
            except OSError:
                pass
        if release_error is not None:
            raise release_error


def load_lifecycle_records(
    cwd: Path,
    *,
    registry_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    path = _canonical(registry_path or _default_registry_path(cwd))
    return _lifecycle_records(_read_registry(path))


def _valid_authority_timestamp(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _validate_registration_snapshot(value: object, *, branch: object, depth: int,
                                    allow_unreleased: bool = False) -> None:
    fields = {"path", "branch", "generation", "owner", "registered_at",
              "authority_since", "authority_until", "released_at"}
    if (depth > MAX_TRANSFER_HISTORY or not isinstance(value, dict)
            or not fields <= value.keys()
            or set(value) - (fields | {"transfer_registration", "previous_registration"})
            or not isinstance(value.get("path"), str) or not Path(value["path"]).is_absolute()
            or value.get("branch") != branch or not isinstance(value.get("owner"), str)
            or not value["owner"] or not _valid_generation(value.get("generation"))
            or any(not _valid_authority_timestamp(value.get(key))
                   and not (allow_unreleased and value.get(key) is None)
                   for key in ("registered_at", "authority_since", "authority_until", "released_at"))):
        raise WorktreeLifecycleError("worktree lifecycle predecessor evidence is invalid")
    transfer = value.get("transfer_registration")
    if transfer is not None:
        _validate_transfer_registration(transfer, branch=branch, owner=value["owner"], depth=depth + 1)
    previous = value.get("previous_registration")
    if previous is not None:
        _validate_registration_snapshot(previous, branch=branch, depth=depth + 1)
        if previous["owner"] != value["owner"]:
            raise WorktreeLifecycleError("worktree lifecycle predecessor move evidence is invalid")


def _validate_transfer_registration(value: object, *, branch: object, owner: object, depth: int = 0) -> None:
    """Screen the bounded historical anchor independently of the live epoch."""
    required = {"state", "issue", "pending_comment_id", "pending_digest", "epoch", "path", "branch",
                "generation", "owner", "authority_since", "registration_read_at", "candidate_readback"}
    pinned_fields = {"ack_comment_id", "ack_digest", "ack_at", "verified_through"}
    if (depth > MAX_TRANSFER_HISTORY or not isinstance(value, dict) or value.get("state") not in {"prepared", "pinned"}
            or not required <= value.keys()
            or set(value) - (required | {"predecessor_registration"}
                             | (pinned_fields if value.get("state") == "pinned" else set()))
            or (value.get("state") == "pinned" and not pinned_fields <= value.keys())
            or type(value.get("issue")) is not int or value["issue"] < 1
            or type(value.get("pending_comment_id")) is not int or value["pending_comment_id"] < 1
            or not isinstance(value.get("pending_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", value["pending_digest"])
            or not _valid_generation(value.get("epoch"))
            or not _valid_generation(value.get("generation"))
            or not isinstance(value.get("path"), str) or len(value["path"]) > 4096
            or not Path(value["path"]).is_absolute()
            or value.get("branch") != branch or value.get("owner") != owner
            or not _valid_authority_timestamp(value.get("authority_since"))
            or not _valid_authority_timestamp(value.get("registration_read_at"))
            or not isinstance(value.get("candidate_readback"), dict)):
        raise WorktreeLifecycleError("worktree transfer registration is invalid")
    candidate = value["candidate_readback"]
    if (set(candidate) != {"branch", "base", "base_sha", "head", "changed_files", "clean", "observed_at"}
            or candidate.get("branch") != branch or candidate.get("clean") is not True
            or not _valid_authority_timestamp(candidate.get("observed_at"))
            or not value["authority_since"] <= candidate["observed_at"] <= value["registration_read_at"]
            or candidate.get("base") not in ("main", candidate.get("base_sha"))
            or any(not isinstance(candidate.get(k), str) or not re.fullmatch(r"[0-9a-f]{40,64}", candidate[k])
                   for k in ("base_sha", "head"))
            or not isinstance(candidate.get("changed_files"), list)
            or len(candidate["changed_files"]) > 4096
            or not all(isinstance(p, str) and 0 < len(p) <= 4096 for p in candidate["changed_files"])
            or sorted(set(candidate["changed_files"])) != candidate["changed_files"]):
        raise WorktreeLifecycleError("worktree transfer candidate is invalid")
    predecessor = value.get("predecessor_registration")
    if predecessor is not None:
        _validate_registration_snapshot(predecessor, branch=branch, depth=depth + 1)
    if value["state"] == "pinned":
        if (type(value.get("ack_comment_id")) is not int or value["ack_comment_id"] < 1
                or value["ack_comment_id"] == value["pending_comment_id"]
                or not isinstance(value.get("ack_digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["ack_digest"])
                or not _valid_authority_timestamp(value.get("ack_at"))
                or not _valid_authority_timestamp(value.get("verified_through"))
                or value["authority_since"] > value["registration_read_at"]
                or max(value["registration_read_at"], candidate["observed_at"]) >= value["ack_at"]
                or value["ack_at"] + 1 > value["verified_through"]):
            raise WorktreeLifecycleError("worktree transfer pin is invalid")


def assert_operator_registration_pinned(record: Mapping[str, Any]) -> None:
    """Reject incomplete or stale operator registrations, without granting authority.

    Callers must independently validate claim, comments, writer and publication
    evidence. Ordinary records without an operator registration are unchanged.
    """
    if "operator_registration" not in record:
        return
    proof = record.get("operator_registration")
    required = {"state", "issue", "pending_comment_id", "pending_digest", "predecessor",
                "branch_history_digest", "candidate_readback", "epoch", "authority_since",
                "registration_read_at", "ack_intent", "ack_comment_id", "ack_digest", "ack_at", "verified_through"}
    if (not isinstance(proof, dict) or set(proof) != required or proof.get("state") != "pinned"
            or type(proof.get("issue")) is not int or proof["issue"] < 1
            or not isinstance(proof.get("branch_history_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["branch_history_digest"])
            or not _valid_generation(proof.get("epoch"))
            or proof.get("epoch") != record.get("registration_epoch")
            or not _valid_authority_timestamp(proof.get("authority_since"))
            or proof.get("authority_since") != record.get("authority_since")
            or type(proof.get("pending_comment_id")) is not int or proof["pending_comment_id"] < 1
            or type(proof.get("ack_comment_id")) is not int or proof["ack_comment_id"] < 1
            or proof["pending_comment_id"] == proof["ack_comment_id"]
            or any(not isinstance(proof.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", proof[k])
                   for k in ("pending_digest", "ack_digest"))
            or not _valid_authority_timestamp(proof.get("registration_read_at"))
            or not isinstance(proof.get("ack_intent"), dict)
            or set(proof["ack_intent"]) != {"attempt_id", "intent_at"}
            or not _valid_generation(proof["ack_intent"].get("attempt_id"))
            or not _valid_authority_timestamp(proof["ack_intent"].get("intent_at"))
            or not _valid_authority_timestamp(proof.get("ack_at"))
            or not _valid_authority_timestamp(proof.get("verified_through"))
            or not proof["authority_since"] <= proof["registration_read_at"] <= proof["ack_intent"]["intent_at"] < proof["ack_at"]
            or proof["ack_at"] + 1 > proof["verified_through"]
            or not _valid_authority_timestamp(record.get("expires_at"))
            or proof["verified_through"] > record["expires_at"]):
        raise WorktreeLifecycleError("operator registration is unpinned or its epoch changed")
    predecessor = proof["predecessor"]
    candidate = proof["candidate_readback"]
    if (not isinstance(predecessor, dict) or not isinstance(candidate, dict)
            or any(k in predecessor for k in ("prior_owner", "previous_registration", "transfer_registration", "operator_registration"))
            or predecessor.get("status") != "active" or predecessor.get("owner") == record.get("owner")
            or not _valid_authority_timestamp(predecessor.get("expires_at"))
            or predecessor["expires_at"] > proof["authority_since"]
            or any(predecessor.get(k) != record.get(k) for k in ("path", "branch", "generation"))
            or not isinstance(record.get("prior_owner"), dict)
            or record["prior_owner"].get("released_at") is not None
            or any(record["prior_owner"].get(k) != predecessor.get(k)
                   for k in ("path", "branch", "generation", "owner", "registered_at"))
            or set(candidate) not in ({"branch", "base", "base_sha", "head", "changed_files", "clean", "observed_at"},
                                      {"branch", "base", "base_sha", "head", "changed_files", "clean", "observed_at", "dirty_material"})
            or candidate.get("branch") != record.get("branch")
            or candidate.get("clean") is not ("dirty_material" not in candidate)
            or ("dirty_material" in candidate and (proof["issue"] != 6560
                or not _valid_dirty_material(candidate["dirty_material"])))
            or not isinstance(candidate.get("base"), str)
            or any(not isinstance(candidate.get(k), str) or not re.fullmatch(r"[0-9a-f]{40,64}", candidate[k])
                   for k in ("base_sha", "head"))
            or not isinstance(candidate.get("changed_files"), list)
            or not all(isinstance(item, str) and item for item in candidate["changed_files"])
            or sorted(set(candidate["changed_files"])) != candidate["changed_files"]
            or not _valid_authority_timestamp(candidate.get("observed_at"))
            or candidate["observed_at"] > proof["registration_read_at"]):
        raise WorktreeLifecycleError("operator registration evidence is invalid")
    _validate_authority_record(str(predecessor.get("path")), predecessor)


def _validate_authority_record(key: str, record: object, *, allow_prepared_operator: bool = False) -> dict[str, object]:
    if not isinstance(record, dict):
        raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    if not allow_prepared_operator:
        assert_operator_registration_pinned(record)
    path = record.get("path")
    branch = record.get("branch")
    owner = record.get("owner")
    status = record.get("status")
    registered_at = record.get("registered_at")
    heartbeat_at = record.get("heartbeat_at")
    expires_at = record.get("expires_at")
    if (
        not isinstance(path, str)
        or path != key
        or not Path(path).is_absolute()
        or ".." in Path(path).parts
        # Snapshot reports validate this same key through their open mount.
        # Live lifecycle callers still require the live canonical pathname.
        or (_RECOVERY_SNAPSHOT.get() is None and str(_canonical(Path(path))) != key)
        or not isinstance(branch, str)
        or not branch
        or not isinstance(owner, str)
        or not owner.strip()
        or not _valid_generation(record.get("generation"))
        or status
        not in {
            "active",
            "released",
            "complete",
            "removal_pending",
            "removed",
            "missing_preserved",
        }
        or not _valid_authority_timestamp(registered_at)
        or not _valid_authority_timestamp(heartbeat_at)
        or not _valid_authority_timestamp(expires_at)
        or registered_at > heartbeat_at
        or heartbeat_at > expires_at
    ):
        raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    if status in {"released", "complete"}:
        terminal = record.get(f"{status}_at")
        if not _valid_authority_timestamp(terminal) or terminal != expires_at:
            raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    for field in ("authority_since", "owner_since", "authority_until"):
        if field in record and not _valid_authority_timestamp(record[field]):
            raise WorktreeLifecycleError("worktree lifecycle validity evidence is invalid")
    if "authority_since" in record and record["authority_since"] > heartbeat_at:
        raise WorktreeLifecycleError("worktree lifecycle validity evidence is invalid")
    if "authority_until" in record and record["authority_until"] > expires_at:
        raise WorktreeLifecycleError("worktree lifecycle validity evidence is invalid")
    if "registration_epoch" in record and not _valid_generation(record["registration_epoch"]):
        raise WorktreeLifecycleError("worktree registration epoch is invalid")
    if "transfer_registration" in record:
        _validate_transfer_registration(record["transfer_registration"], branch=branch, owner=owner)
    for prior_owner in (record.get("prior_owner"), record.get("previous_registration")):
        if prior_owner is not None:
            _validate_registration_snapshot(prior_owner, branch=branch, depth=0, allow_unreleased=True)
    if status == "removal_pending":
        if (
            record.get("removal_pending_from_status")
            not in {"active", "released", "complete"}
            or not _valid_authority_timestamp(record.get("removal_pending_at"))
        ):
            raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    if status == "removed" and not _valid_authority_timestamp(record.get("removed_at")):
        raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    if status == "missing_preserved" and (
        not _valid_authority_timestamp(record.get("missing_preserved_at"))
        or record["missing_preserved_at"] < expires_at
        or record.get("missing_preserved_by") != owner
        or record.get("missing_preserved_disposition") != "retain-branch"
        or not isinstance(record.get("missing_preserved_branch_head"), str)
        or not re.fullmatch(r"[0-9a-f]{40,64}", record["missing_preserved_branch_head"])
        or any(
            name in record
            for name in (
                "removed_at",
                "removal_pending_at",
                "removal_pending_from_status",
                "released_at",
                "complete_at",
            )
        )
    ):
        raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    prior = record.get("prior_bindings", [])
    if not isinstance(prior, list) or len(prior) > MAX_PRIOR_BINDINGS:
        raise WorktreeLifecycleError("worktree lifecycle record is invalid")
    prior_branches: set[str] = set()
    for binding in prior:
        if (
            not isinstance(binding, dict)
            or set(binding) != {"branch", "removed_at"}
            or not isinstance(binding.get("branch"), str)
            or not binding["branch"]
            or binding["branch"] == branch
            or binding["branch"] in prior_branches
            or not _valid_authority_timestamp(binding.get("removed_at"))
        ):
            raise WorktreeLifecycleError("worktree lifecycle record is invalid")
        prior_branches.add(binding["branch"])
    return dict(record)


def _branch_history_digest(records: dict[str, Any], branch: str) -> str:
    """Fingerprint the exact registry rows for one branch, not an authorization."""
    if not isinstance(records, dict) or not isinstance(branch, str) or not branch:
        raise WorktreeLifecycleError("worktree branch history is invalid")
    relevant: dict[str, Any] = {}
    for key, record in records.items():
        if not isinstance(key, str) or not isinstance(record, dict):
            raise WorktreeLifecycleError("worktree branch history is invalid")
        if record.get("branch") == branch:
            _validate_authority_record(key, record)
            relevant[key] = record
    try:
        body = json.dumps(relevant, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WorktreeLifecycleError("worktree branch history is invalid") from exc
    return hashlib.sha256(body).hexdigest()


def _operator_branch_history_digest(records: dict[str, Any], *, branch: str, worktree: Path) -> str:
    """Require the same raw relevance and checkout boundary as native admission."""
    selected = _select_authority_records(records, candidate_branch=branch, candidate_paths={str(worktree)})
    if any(key != str(worktree) for key in selected):
        raise WorktreeLifecycleError("operator branch history is ambiguous")
    return _branch_history_digest(records, branch)


def _live_worktree_entries(cwd: Path) -> list[dict[str, str]]:
    entries = git_hygiene._parse_worktrees(
        git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
    )
    if not entries or any(
        not isinstance(entry.get("worktree"), str)
        or not Path(entry["worktree"]).is_absolute()
        or (
            "bare" not in entry
            and (
                not re.fullmatch(r"[0-9a-f]{40,64}", entry.get("HEAD", ""))
                or not (
                    "detached" in entry
                    or entry.get("branch", "").startswith("refs/heads/")
                )
            )
        )
        for entry in entries
    ):
        raise WorktreeLifecycleError("git worktree census is invalid")
    return entries


def _validate_missing_preserved_binding(
    cwd: Path,
    key: str,
    record: object,
    *,
    live_entries: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    """Validate a terminal preservation record while its checkout stays absent."""

    validated = _validate_authority_record(key, record)
    if validated.get("status") != "missing_preserved":
        return validated
    canonical = _canonical(Path(key))
    if str(canonical) != key or os.path.lexists(key):
        raise WorktreeLifecycleError("missing-preserved lifecycle path was recreated")
    entries = live_entries if live_entries is not None else _live_worktree_entries(cwd)
    if any(
        isinstance(entry.get("worktree"), str)
        and _same_worktree_path_identity(entry["worktree"], canonical)
        for entry in entries
    ):
        raise WorktreeLifecycleError("missing-preserved Git worktree was recreated")
    branch = validated.get("branch")
    if not isinstance(branch, str):
        raise WorktreeLifecycleError("missing-preserved lifecycle record is invalid")
    head = git_hygiene.run_git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd
    )
    if not re.fullmatch(r"[0-9a-f]{40,64}", head):
        raise WorktreeLifecycleError("missing-preserved branch ref is unavailable")
    return validated


def _select_authority_records(
    raw_records: object,
    *,
    candidate_branch: str | None,
    candidate_paths: set[str] | None = None,
    allow_prepared_operator: bool = False,
) -> dict[str, dict[str, object]]:
    """Select records whose branch identity can affect one cleanup candidate.

    Targeted cleanup must not turn an old, unrelated checkout into a global
    availability dependency.  Branch and prior-binding identity are therefore
    inspected first.  A record that cannot prove it is unrelated remains
    fail-closed; a relevant record still receives the complete authority and
    live-generation validation below.
    """

    if not isinstance(raw_records, dict):
        raise WorktreeLifecycleError("worktree lifecycle registry is invalid")
    selected: dict[str, dict[str, object]] = {}
    for key, value in raw_records.items():
        if (not isinstance(key, str) or not isinstance(value, dict)
                or value.get("path") != key or not Path(key).is_absolute()):
            raise WorktreeLifecycleError("worktree lifecycle record is invalid")
        branch = value.get("branch")
        prior = value.get("prior_bindings", [])
        if not isinstance(branch, str) or not branch or not isinstance(prior, list):
            raise WorktreeLifecycleError("worktree lifecycle record is invalid")
        prior_branches: list[str] = []
        for binding in prior:
            if (
                not isinstance(binding, dict)
                or not isinstance(binding.get("branch"), str)
                or not binding["branch"]
            ):
                raise WorktreeLifecycleError("worktree lifecycle record is invalid")
            prior_branches.append(binding["branch"])
        relevant = (
            candidate_branch is None
            or candidate_branch in {branch, *prior_branches}
            or key in (candidate_paths or set())
            or value.get("path") in (candidate_paths or set())
        )
        if relevant:
            selected[key] = _validate_authority_record(key, value, allow_prepared_operator=allow_prepared_operator)
    return selected


def load_lifecycle_authority(
    cwd: Path,
    *,
    candidate_branch: str | None = None,
    registry_path: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Return a generation-bound, fail-closed lifecycle authority snapshot.

    Unlike report-mode ``load_lifecycle_records``, destructive consumers may
    not interpret a missing registry or filtered malformed row as an empty
    authority set. Slow Git/marker reads stay outside the shared registry lock;
    a second locked read proves that the optimistic snapshot did not change.
    """

    path = _canonical(registry_path or _default_registry_path(cwd))
    initial_live_entries = (
        git_hygiene._parse_worktrees(
            git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
        )
        if candidate_branch is not None
        else []
    )
    candidate_paths = {
        str(_canonical(Path(entry["worktree"])))
        for entry in initial_live_entries
        if candidate_branch is not None
        and isinstance(entry.get("worktree"), str)
        and entry.get("branch", "").removeprefix("refs/heads/") == candidate_branch
    }
    if not path.is_file() or path.is_symlink():
        raise WorktreeLifecycleError("worktree lifecycle registry is missing")
    with _registry_lock(path):
        if not path.is_file() or path.is_symlink():
            raise WorktreeLifecycleError("worktree lifecycle registry is missing")
        payload = _read_registry(path)
        snapshot = _select_authority_records(
            payload.get("worktrees"),
            candidate_branch=candidate_branch,
            candidate_paths=candidate_paths,
        )

    bound = _bind_live_generations(cwd, snapshot)
    live_entries = git_hygiene._parse_worktrees(
        git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
    )
    live_by_path = {
        str(_canonical(Path(entry["worktree"]))): entry
        for entry in live_entries
        if isinstance(entry.get("worktree"), str)
    }
    current_candidate_paths = {
        key
        for key, entry in live_by_path.items()
        if candidate_branch is not None
        and entry.get("branch", "").removeprefix("refs/heads/") == candidate_branch
    }
    if current_candidate_paths != candidate_paths:
        raise WorktreeLifecycleError("worktree lifecycle authority changed")
    if any(
        record.get("status") != "removed"
        and not _valid_generation(record.get("generation"))
        for record in bound.values()
    ):
        raise WorktreeLifecycleError("worktree lifecycle generation is unavailable")
    for key, record in bound.items():
        entry = live_by_path.get(key)
        if record.get("status") == "missing_preserved":
            _validate_missing_preserved_binding(
                cwd,
                key,
                record,
                live_entries=live_entries,
            )
            if entry is not None:
                raise WorktreeLifecycleError("preserved lifecycle path is live")
            continue
        if record.get("status") == "removed":
            if entry is not None:
                raise WorktreeLifecycleError("preserved lifecycle path is live")
            continue
        if (
            entry is None
            or entry.get("branch", "").removeprefix("refs/heads/")
            != record.get("branch")
        ):
            raise WorktreeLifecycleError("worktree lifecycle identity is unavailable")

    with _registry_lock(path):
        if not path.is_file() or path.is_symlink():
            raise WorktreeLifecycleError("worktree lifecycle registry is missing")
        current = _select_authority_records(
            _read_registry(path).get("worktrees"),
            candidate_branch=candidate_branch,
            candidate_paths=current_candidate_paths,
        )
        if current != snapshot:
            raise WorktreeLifecycleError("worktree lifecycle authority changed")
    return {key: dict(value) for key, value in bound.items()}


def _lifecycle_authority_under_registry_lock(
    cwd: Path,
    path: Path,
    *,
    candidate_branch: str,
    allow_released_history: bool = False,
    permitted_probe_paths: set[str] | None = None,
    registry_reader: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, dict[str, object]]:
    """Read complete candidate authority while the caller holds the registry lock."""
    read_registry = registry_reader or _read_registry

    if not path.is_file() or path.is_symlink():
        raise WorktreeLifecycleError("worktree lifecycle registry is missing")
    initial_live_entries = git_hygiene._parse_worktrees(
        git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
    )
    candidate_paths = {
        str(_canonical(Path(entry["worktree"])))
        for entry in initial_live_entries
        if isinstance(entry.get("worktree"), str)
        and entry.get("branch", "").removeprefix("refs/heads/") == candidate_branch
    }
    snapshot = _select_authority_records(
        read_registry(path).get("worktrees"),
        candidate_branch=candidate_branch,
        candidate_paths=candidate_paths,
    )
    live_entries = git_hygiene._parse_worktrees(
        git_hygiene.run_git(["worktree", "list", "--porcelain"], cwd)
    )
    live_by_path = {
        str(_canonical(Path(entry["worktree"]))): entry
        for entry in live_entries
        if isinstance(entry.get("worktree"), str)
    }
    current_candidate_paths = {
        key
        for key, entry in live_by_path.items()
        if entry.get("branch", "").removeprefix("refs/heads/") == candidate_branch
    }
    if current_candidate_paths != candidate_paths:
        raise WorktreeLifecycleError("worktree lifecycle authority changed")
    ignored_history: set[str] = set()
    if allow_released_history:
        active = [row for key, row in snapshot.items() if key in current_candidate_paths
                  and row.get("status") == "active"]
        previous = active[0].get("previous_registration") if len(active) == 1 else None
        if isinstance(previous, dict) and _valid_authority_timestamp(previous.get("released_at")):
            for key, row in snapshot.items():
                if (key not in current_candidate_paths and row.get("status") == "released"
                        and key not in live_by_path and not Path(key).exists()
                        and _valid_authority_timestamp(row.get("released_at"))
                        and row["released_at"] <= previous["released_at"]):
                    if row["released_at"] == previous["released_at"]:
                        if any(row.get(field) != value for field, value in previous.items()):
                            raise WorktreeLifecycleError("released predecessor registration conflicts")
                    ignored_history.add(key)
    if permitted_probe_paths is not None and any(
        key not in permitted_probe_paths and row.get("status") not in {"removed", "missing_preserved"}
        for key, row in snapshot.items() if key not in ignored_history
    ):
        raise WorktreeLifecycleError("lifecycle authority contains an unqualified checkout")
    bound = _bind_live_generations(cwd, {key: row for key, row in snapshot.items() if key not in ignored_history})
    if any(
        record.get("status") != "removed"
        and not _valid_generation(record.get("generation"))
        for record in bound.values()
    ):
        raise WorktreeLifecycleError("worktree lifecycle generation is unavailable")
    for key, record in bound.items():
        entry = live_by_path.get(key)
        if record.get("status") == "missing_preserved":
            _validate_missing_preserved_binding(
                cwd,
                key,
                record,
                live_entries=live_entries,
            )
            if entry is not None:
                raise WorktreeLifecycleError("preserved lifecycle path is live")
            continue
        if record.get("status") == "removed":
            if entry is not None:
                raise WorktreeLifecycleError("preserved lifecycle path is live")
            continue
        if (
            entry is None
            or entry.get("branch", "").removeprefix("refs/heads/")
            != record.get("branch")
        ):
            raise WorktreeLifecycleError("worktree lifecycle identity is unavailable")
    current = _select_authority_records(
        read_registry(path).get("worktrees"),
        candidate_branch=candidate_branch,
        candidate_paths=current_candidate_paths,
    )
    if current != snapshot:
        raise WorktreeLifecycleError("worktree lifecycle authority changed")
    return {key: dict(value) for key, value in bound.items()}


@contextmanager
def locked_lifecycle_authority(
    cwd: Path,
    *,
    candidate_branch: str,
    registry_path: Path | None = None,
    allow_released_history: bool = False,
    permitted_probe_paths: set[str] | None = None,
) -> Iterator[Callable[[], dict[str, dict[str, object]]]]:
    """Fence lifecycle writers and yield a repeatable candidate authority reader."""

    path = _canonical(registry_path or _default_registry_path(cwd))
    with _registry_lock(path):
        yield lambda: _lifecycle_authority_under_registry_lock(
            cwd,
            path,
            candidate_branch=candidate_branch,
            allow_released_history=allow_released_history,
            permitted_probe_paths=permitted_probe_paths,
        )


def _assert_registration_available(
    record: dict[str, Any] | None,
    *,
    owner: str,
    now: float,
) -> None:
    expiry = record.get("expires_at") if record is not None else None
    active_for_other_owner = (
        record is not None
        and record.get("owner") != owner
        and record.get("status") == "active"
        and (
            not isinstance(expiry, (int, float))
            or isinstance(expiry, bool)
            or not math.isfinite(expiry)
            or expiry > now
        )
    )
    if active_for_other_owner:
        raise WorktreeLifecycleError("worktree has an active lifecycle owner")
    if record is not None and record.get("status") == "missing_preserved":
        raise WorktreeLifecycleError(
            "missing-preserved worktree path cannot be reused"
        )


def _assert_no_missing_preserved_path_alias(
    worktrees: dict[str, Any], requested: Path
) -> None:
    """Reject case/normalisation aliases of terminally preserved paths."""

    requested_identities = git_hygiene._path_identities(str(requested))
    for key, record in worktrees.items():
        if not isinstance(record, dict) or record.get("status") != "missing_preserved":
            continue
        recorded_path = record.get("path")
        if not isinstance(key, str) or not isinstance(recorded_path, str):
            raise WorktreeLifecycleError("missing-preserved lifecycle record is invalid")
        preserved_identities = git_hygiene._path_identities(key)
        preserved_identities |= git_hygiene._path_identities(recorded_path)
        if requested_identities & preserved_identities:
            raise WorktreeLifecycleError(
                "missing-preserved worktree path cannot be reused"
            )


def _lifecycle_update_snapshot(
    registry_path: Path,
    *,
    worktree: Path,
    owner: str,
    statuses: set[str],
    error: str,
    operator: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Capture target authority under a short lock for optimistic revalidation."""

    requested = _canonical(worktree)
    lock = _locked_existing_registry(registry_path) if operator else _registry_lock(registry_path)
    with lock as read_registry:
        if operator:
            if read_registry is None:
                raise WorktreeLifecycleError("operator registry reader is unavailable")
            payload = read_registry(registry_path)
        else:
            payload = _read_registry(registry_path)
        value = payload["worktrees"].get(str(requested))
        record = dict(value) if isinstance(value, dict) else None
        if (
            record is None
            or record.get("path") != str(requested)
            or record.get("owner") != owner
            or record.get("status") not in statuses
        ):
            raise WorktreeLifecycleError(error)
        return requested, record


def _transfer_comment(comment: object, *, issue: int, pr: int | None,
                      receipt_key: str = "lifecycle_handoff_receipt.v1") -> tuple[dict[str, Any], float, str]:
    """Validate a fresh controller-supplied GitHub comment readback."""
    import yaml

    if receipt_key not in {"lifecycle_handoff_receipt.v1", "operator_reconciliation.v1"}:
        raise WorktreeLifecycleError("handoff comment type is invalid")

    class UniqueLoader(yaml.SafeLoader):
        pass

    def unique_mapping(loader: Any, node: Any) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for key, value in loader.construct_pairs(node):
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)
    allowed = {f"https://api.github.com/repos/RasmusTho/agentic-pkm-mvp/issues/{number}"
               for number in (issue, pr) if number is not None}
    if (not isinstance(comment, dict) or type(comment.get("id")) is not int or comment["id"] < 1
            or comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}
            or not isinstance(comment.get("user"), dict) or comment["user"].get("login") != "RasmusTho"
            or comment.get("issue_url") not in allowed or not isinstance(comment.get("body"), str)
            or len(comment["body"].encode()) > 65536
            or not isinstance(comment.get("created_at"), str)
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", comment["created_at"])
            or comment.get("updated_at") != comment["created_at"]):
        raise WorktreeLifecycleError("handoff comment is missing, edited or unauthenticated")
    try:
        at = datetime.strptime(comment["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        body = comment["body"]
        match = re.fullmatch(r"\s*```(?:yaml|yml|json)\s*\n(.*?)\n```\s*", body, re.S)
        parsed = yaml.load(match.group(1) if match else body, Loader=UniqueLoader)
    except (ValueError, TypeError, yaml.YAMLError, RecursionError) as exc:
        raise WorktreeLifecycleError("handoff comment is malformed") from exc
    authority_keys = {"lifecycle_handoff_receipt.v1", "operator_reconciliation.v1"}
    if isinstance(parsed, dict) and len(authority_keys.intersection(parsed)) > 1:
        raise WorktreeLifecycleError("handoff comment has mixed authority")
    if receipt_key == "operator_reconciliation.v1" and (not isinstance(parsed, dict) or set(parsed) != {receipt_key}):
        raise WorktreeLifecycleError("operator reconciliation comment has mixed authority")
    receipt = parsed.get(receipt_key) if isinstance(parsed, dict) else None
    if not isinstance(receipt, dict):
        raise WorktreeLifecycleError("handoff comment is malformed")
    return receipt, at, hashlib.sha256(body.encode()).hexdigest()


def _transfer_candidate(cwd: Path, *, worktree: Path, receipt: dict[str, Any], base_sha: str,
                        observed_at: float, verify_base_ref: bool = True) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{40,64}", base_sha):
        raise WorktreeLifecycleError("transfer base SHA is invalid")
    base = receipt.get("base")
    if base not in ("main", base_sha):
        raise WorktreeLifecycleError("transfer base is invalid")
    try:
        git = git_hygiene.run_git
        head = git(["-C", str(worktree), "rev-parse", "--verify", "HEAD^{commit}"], cwd)
        base_to_check = base if verify_base_ref else base_sha
        resolved_base = git(["-C", str(worktree), "rev-parse", "--verify", f"{base_to_check}^{{commit}}"], cwd)
        dirty = git(["-C", str(worktree), "status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd)
        changed = git(["-C", str(worktree), "diff", "--name-only", "--find-renames", "-z", f"{base_sha}...{head}"], cwd)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise WorktreeLifecycleError("transfer candidate readback is unavailable") from exc
    files = sorted(p for p in changed.split("\0") if p)
    if (dirty or resolved_base != base_sha or head != receipt.get("unpublished_candidate_head")
            or files != receipt.get("changed_files")):
        raise WorktreeLifecycleError("transfer candidate is dirty or differs from the receipt")
    return {"branch": receipt["branch"], "base": base, "base_sha": base_sha, "head": head,
            "changed_files": files, "clean": True, "observed_at": observed_at}


def _assert_local_history_precedes_remote(prior: object, receipt: dict[str, Any]) -> None:
    """Admit this host's last owner only as history before a remote predecessor.

    The trusted coordinator's reconciled remote readback names the immediate
    predecessor of a cross-host transfer. A local owner that was not released,
    or whose release does not precede the remote claim, is unresolved history.
    """
    remote = receipt.get("predecessor_dispatcher")
    value = remote.get("claimed_at") if isinstance(remote, dict) else None
    try:
        claimed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError:
        claimed = None
    if claimed is None or claimed.tzinfo is None:
        raise WorktreeLifecycleError("remote predecessor claim time is invalid")
    if prior is not None and (not isinstance(prior, dict)
            or not _valid_authority_timestamp(prior.get("released_at"))
            or not _valid_authority_timestamp(prior.get("authority_until"))
            or prior["authority_until"] > prior["released_at"]
            or prior["released_at"] >= claimed.timestamp()):
        raise WorktreeLifecycleError(
            "local predecessor history is unreleased or overlaps the remote predecessor; reconcile through maintenance")


def _screen_transfer_workspace(cwd: Path, worktree: Path, workspace_root: Path) -> None:
    """Keep host checkouts disjoint from the model workspace root."""
    if not workspace_root.is_absolute() or _canonical(workspace_root) == Path("/"):
        raise WorktreeLifecycleError("controller workspace root is invalid")
    root = _canonical(workspace_root)
    if any(path.is_relative_to(root) or root.is_relative_to(path)
           for path in (_canonical(cwd), _canonical(worktree))):
        raise WorktreeLifecycleError("transfer checkout must be outside model workspaces")


def _screen_transfer_worktree_inventory(cwd: Path, workspace_root: Path,
                                        records: Mapping[str, Any], live: list[dict[str, Any]]) -> None:
    """Apply the same workspace boundary to registered and live checkouts."""
    for value in [*records, *(row.get("worktree") for row in live)]:
        if not isinstance(value, str):
            raise WorktreeLifecycleError("lifecycle checkout path is unavailable")
        _screen_transfer_workspace(cwd, Path(value), workspace_root)


def prepare_transfer_registration(cwd: Path, *, worktree: Path, owner: str, issue: int,
                                  pending_comment: dict[str, Any], base_sha: str,
                                  workspace_root: Path,
                                  pr: int | None = None, registry_path: Path | None = None,
                                  now: float | None = None) -> dict[str, Any]:
    """Read H1 and reserve the existing row before the successor posts its ACK."""
    receipt, pending_at, digest = _transfer_comment(pending_comment, issue=issue, pr=pr)
    _screen_transfer_workspace(cwd, worktree, workspace_root)
    path = _canonical(registry_path or _default_registry_path(cwd))
    if path != _canonical(_default_registry_path(cwd)):
        raise WorktreeLifecycleError("transfer requires the repository's existing lifecycle registry")
    requested, snapshot = _lifecycle_update_snapshot(path, worktree=worktree, owner=owner,
                        statuses={"active"}, error="active successor registration is required")
    canonical, branch = _worktree_identity(cwd, worktree)
    generation = _worktree_generation(cwd, canonical, create=False)
    if "operator_registration" in snapshot:
        raise WorktreeLifecycleError("operator registration is not a predecessor handoff")
    predecessor = snapshot.get("prior_owner")
    remote_dispatcher = receipt.get("predecessor_dispatcher")
    if remote_dispatcher is not None:
        if not isinstance(remote_dispatcher, dict) or remote_dispatcher.get("history_reconciled") is not True:
            raise WorktreeLifecycleError("remote predecessor history is unreconciled")
        # The reconciled remote readback is the immediate predecessor; this
        # host's own last owner is older history and is not recorded as one.
        _assert_local_history_precedes_remote(predecessor, receipt)
        predecessor = None
    elif isinstance(predecessor, dict):
        if ("transfer_registration" in predecessor
                and (not isinstance(predecessor["transfer_registration"], dict)
                     or predecessor["transfer_registration"].get("state") != "pinned")):
            raise WorktreeLifecycleError("predecessor transfer history is unproved; reconcile through maintenance")
        if not _valid_authority_timestamp(predecessor.get("released_at")):
            raise WorktreeLifecycleError("predecessor registration ended without release; reconcile through maintenance")
    if (canonical != requested or receipt.get("issue") != issue or receipt.get("branch") != branch
            or receipt.get("writable_worktree") != str(canonical)
            or receipt.get("successor_acknowledgment") is not None
            or not isinstance(receipt.get("successor"), dict)
            or receipt["successor"].get("session") != owner):
        raise WorktreeLifecycleError("pending handoff does not bind the successor registration")
    candidate = _transfer_candidate(cwd, worktree=canonical, receipt=receipt, base_sha=base_sha,
                                    observed_at=time.time() if now is None else now)
    candidate["observed_at"] = time.time() if now is None else now
    with _locked_registry(path) as payload:
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        if (record != snapshot or not isinstance(record, dict) or record.get("status") != "active"
                or record.get("branch") != branch or record.get("generation") != generation
                or not _valid_generation(record.get("registration_epoch"))
                or not _valid_authority_timestamp(record.get("authority_since"))
                or not _valid_authority_timestamp(record.get("expires_at"))
                or not _valid_authority_timestamp(record.get("heartbeat_at")) or timestamp < record["heartbeat_at"]
                or candidate["observed_at"] > timestamp
                or timestamp >= record["expires_at"] or pending_at + 1 > timestamp
                or (isinstance(record.get("transfer_registration"), dict)
                    and record["transfer_registration"].get("state") == "pinned")):
            raise WorktreeLifecycleError("successor registration or pending transfer changed")
        existing = record.get("transfer_registration")
        if (isinstance(existing, dict) and existing.get("state") == "prepared"
                and existing.get("epoch") == record["registration_epoch"]
                and existing.get("pending_comment_id") == pending_comment["id"]
                and existing.get("pending_digest") == digest):
            _validate_transfer_registration(existing, branch=branch, owner=owner)
            if ({k: v for k, v in candidate.items() if k != "observed_at"}
                    != {k: v for k, v in existing["candidate_readback"].items() if k != "observed_at"}):
                raise WorktreeLifecycleError("prepared transfer candidate changed")
            return {"successor_registration": {"path": existing["path"], "branch": branch, "owner": owner,
                    "generation": generation, "epoch": existing["epoch"],
                    "observed_at": existing["registration_read_at"]},
                    "candidate_readback": existing["candidate_readback"]}
        proof = {"state": "prepared", "issue": issue, "pending_comment_id": pending_comment["id"],
                 "pending_digest": digest, "epoch": record["registration_epoch"], "path": str(canonical),
                 "branch": branch, "generation": generation, "owner": owner,
                 "authority_since": record["authority_since"], "registration_read_at": timestamp,
                 "candidate_readback": candidate}
        if isinstance(predecessor, dict):
            # Preserve the locked predecessor snapshot, including its earlier
            # pinned transfer and moves, as part of this immutable proof.
            proof["predecessor_registration"] = dict(predecessor)
        _validate_transfer_registration(proof, branch=branch, owner=owner)
        record["transfer_registration"] = proof
        return {"successor_registration": {"path": str(canonical), "branch": branch, "owner": owner,
                "generation": generation, "epoch": proof["epoch"], "observed_at": timestamp},
                "candidate_readback": candidate}


def pin_transfer_registration(cwd: Path, *, worktree: Path, owner: str, issue: int,
                              pending_comment: dict[str, Any], ack_comment: dict[str, Any],
                              workspace_root: Path,
                              pr: int | None = None, registry_path: Path | None = None,
                              now: float | None = None) -> dict[str, Any]:
    """Pin the ACK only after its entire server second within the same live epoch."""
    pending, pending_at, pending_digest = _transfer_comment(pending_comment, issue=issue, pr=pr)
    receipt, ack_at, ack_digest = _transfer_comment(ack_comment, issue=issue, pr=pr)
    _screen_transfer_workspace(cwd, worktree, workspace_root)
    path = _canonical(registry_path or _default_registry_path(cwd))
    if path != _canonical(_default_registry_path(cwd)):
        raise WorktreeLifecycleError("transfer requires the repository's existing lifecycle registry")
    requested, snapshot = _lifecycle_update_snapshot(path, worktree=worktree, owner=owner,
                        statuses={"active"}, error="active successor registration is required")
    if "operator_registration" in snapshot:
        raise WorktreeLifecycleError("operator registration is not a predecessor handoff")
    proof = snapshot.get("transfer_registration")
    if not isinstance(proof, dict) or proof.get("state") not in {"prepared", "pinned"}:
        raise WorktreeLifecycleError("prepared transfer is unavailable")
    _validate_transfer_registration(proof, branch=snapshot.get("branch"), owner=owner)
    if proof["state"] == "pinned":
        if (proof.get("pending_comment_id") != pending_comment["id"]
                or proof.get("pending_digest") != pending_digest
                or proof.get("ack_comment_id") != ack_comment["id"]
                or proof.get("ack_digest") != ack_digest or proof.get("ack_at") != ack_at):
            raise WorktreeLifecycleError("pinned transfer cannot be replaced")
        return dict(proof)
    ack = receipt.get("successor_acknowledgment")
    expected_registration = {"path": proof["path"], "branch": proof["branch"], "owner": owner,
                             "generation": proof["generation"], "epoch": proof["epoch"],
                             "observed_at": proof["registration_read_at"]}
    if (pending_comment["id"] != proof["pending_comment_id"] or pending_digest != proof["pending_digest"]
            or pending_at + 1 > ack_at or pending != {k: v for k, v in receipt.items() if k != "successor_acknowledgment"}
            or not isinstance(ack, dict) or ack.get("successor_registration") != expected_registration
            or ack.get("candidate_readback") != proof["candidate_readback"]
            or max(proof["registration_read_at"], proof["candidate_readback"]["observed_at"]) >= ack_at):
        raise WorktreeLifecycleError("acknowledgment differs from the prepared readbacks")
    canonical, branch = _worktree_identity(cwd, worktree)
    generation = _worktree_generation(cwd, canonical, create=False)
    candidate = _transfer_candidate(cwd, worktree=canonical, receipt=pending,
                                    base_sha=proof["candidate_readback"]["base_sha"],
                                    observed_at=proof["candidate_readback"]["observed_at"], verify_base_ref=False)
    if canonical != requested or candidate != proof["candidate_readback"]:
        raise WorktreeLifecycleError("transfer candidate changed before pin")
    with _locked_registry(path) as payload:
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        if (record != snapshot or not isinstance(record, dict) or record.get("status") != "active"
                or record.get("registration_epoch") != proof["epoch"] or record.get("generation") != generation
                or record.get("branch") != branch or record.get("authority_since") != proof["authority_since"]
                or not _valid_authority_timestamp(record.get("expires_at"))
                or not _valid_authority_timestamp(record.get("heartbeat_at")) or timestamp < record["heartbeat_at"]
                or timestamp >= record["expires_at"] or ack_at + 1 > timestamp
                or ack_at + 1 > record["expires_at"]):
            raise WorktreeLifecycleError("successor epoch was not live through the acknowledgment")
        pinned = {**proof, "state": "pinned", "ack_comment_id": ack_comment["id"],
                  "ack_digest": ack_digest, "ack_at": ack_at, "verified_through": timestamp}
        _validate_transfer_registration(pinned, branch=branch, owner=owner)
        record["transfer_registration"] = pinned
        return dict(pinned)


def _valid_dirty_material(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {"tree", "index_sha256", "index_blobs", "file_sha256", "patch_sha256", "backup"}:
        return False
    blobs, files = value.get("index_blobs"), value.get("file_sha256")
    return (isinstance(blobs, dict) and isinstance(files, dict) and len(blobs) == 2
            and set(blobs) == set(files) == {"tests/properties/_machinery.py", "tests/properties/test_guard_at_seam.py"}
            and all(isinstance(k, str) and k for k in blobs)
            and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{40}", v) for v in blobs.values())
            and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in files.values())
            and all(isinstance(value.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", value[k])
                    for k in ("index_sha256", "patch_sha256"))
            and isinstance(value.get("tree"), str) and bool(re.fullmatch(r"[0-9a-f]{40}", value["tree"]))
            and isinstance(value.get("backup"), str) and Path(value["backup"]).is_absolute())


def _dirty_operator_candidate(cwd: Path, *, worktree: Path, receipt: dict[str, Any],
                              base_sha: str, observed_at: float, verify_base_ref: bool) -> dict[str, Any]:
    from app.builderops.legacy_patch_material import verify_material

    spec = receipt.get("dirty_candidate")
    if (receipt.get("issue") != 6560 or not isinstance(spec, dict)
            or set(spec) != {"index_blobs", "file_sha256", "patch_sha256", "backup"}
            or not isinstance(spec.get("index_blobs"), dict)
            or set(spec["index_blobs"]) != {"tests/properties/_machinery.py", "tests/properties/test_guard_at_seam.py"}
            or receipt.get("base") not in ("main", base_sha) or not re.fullmatch(r"[0-9a-f]{40}", base_sha)):
        raise WorktreeLifecycleError("dirty operator candidate contract is invalid")
    try:
        git = git_hygiene.run_git
        head = git(["-C", str(worktree), "rev-parse", "--verify", "HEAD^{commit}"], cwd)
        tree = git(["-C", str(worktree), "rev-parse", "--verify", "HEAD^{tree}"], cwd)
        base = git(["-C", str(worktree), "rev-parse", "--verify", f"{receipt['base'] if verify_base_ref else base_sha}^{{commit}}"], cwd)
        changed = git(["-C", str(worktree), "diff", "--name-only", "--find-renames", "-z", f"{base_sha}...{head}"], cwd)
        index_path = Path(git(["-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-path", "index"], cwd))
        blobs = spec["index_blobs"]
        if not isinstance(blobs, dict) or len(blobs) != 2:
            raise ValueError("expected exactly two selected paths")
        baseline = {}
        for name, oid in blobs.items():
            actual = git(["-C", str(worktree), "rev-parse", "--verify", f"HEAD:{name}"], cwd)
            if actual != oid:
                raise ValueError("selected blob differs from HEAD")
            baseline[name] = subprocess.check_output(["git", "-C", str(worktree), "cat-file", "blob", oid])
        material = verify_material(root=worktree, index=index_path, backup=Path(spec["backup"]),
                                   baseline=baseline, baseline_oids=blobs,
                                   selected_sha256=spec["file_sha256"], patch_sha256=spec["patch_sha256"])
        material.update({"tree": tree, "index_blobs": blobs, "backup": spec["backup"]})
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        raise WorktreeLifecycleError("dirty operator candidate material refused") from exc
    files = sorted(p for p in changed.split("\0") if p)
    if (not _valid_dirty_material(material) or base != base_sha or head != receipt.get("unpublished_candidate_head")
            or files != receipt.get("changed_files") or tree != receipt.get("candidate", {}).get("tree")):
        raise WorktreeLifecycleError("dirty operator candidate differs from receipt")
    return {"branch": receipt["branch"], "base": receipt["base"], "base_sha": base_sha, "head": head,
            "changed_files": files, "clean": False, "observed_at": observed_at, "dirty_material": material}


def _operator_candidate(cwd: Path, *, worktree: Path, receipt: dict[str, Any],
                        base_sha: str, observed_at: float, verify_base_ref: bool = True) -> dict[str, Any]:
    if "dirty_candidate" in receipt:
        return _dirty_operator_candidate(cwd, worktree=worktree, receipt=receipt, base_sha=base_sha,
                                         observed_at=observed_at, verify_base_ref=verify_base_ref)
    # Do not let status hide assume-unchanged or skip-worktree entries.
    try:
        flags = git_hygiene.run_git(["-C", str(worktree), "ls-files", "-v", "-z"], cwd)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise WorktreeLifecycleError("operator candidate index readback unavailable") from exc
    if any(not entry.startswith("H ") for entry in flags.split("\0") if entry):
        raise WorktreeLifecycleError("operator candidate has hidden index flags")
    return _transfer_candidate(cwd, worktree=worktree, receipt=receipt, base_sha=base_sha,
                               observed_at=observed_at, verify_base_ref=verify_base_ref)


def prepare_operator_registration(cwd: Path, *, worktree: Path, owner: str, issue: int,
                                  pending_comment: dict[str, Any], base_sha: str,
                                  workspace_root: Path, expected_branch_history_digest: str,
                                  pr: int | None = None, now: float | None = None,
                                  ttl_seconds: int = DEFAULT_TTL_SECONDS,
                                  before_write: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Atomically register an unacknowledged successor against observed history.

    This records comparisons only. The host must establish authority, claim and
    writer/effect fences independently; consumers must reject prepared records.
    """
    receipt, pending_at, digest = _transfer_comment(
        pending_comment, issue=issue, pr=pr, receipt_key="operator_reconciliation.v1")
    _screen_transfer_workspace(cwd, worktree, workspace_root)
    timestamp = time.time() if now is None else now
    canonical, branch = _worktree_identity(cwd, worktree)
    generation = _worktree_generation(cwd, canonical, create=False)
    predecessor = receipt.get("predecessor_registration")
    if (canonical != _canonical(worktree) or type(issue) is not int or issue < 1
            or receipt.get("issue") != issue or receipt.get("branch") != branch
            or receipt.get("writable_worktree") != str(canonical)
            or not isinstance(receipt.get("successor"), dict)
            or receipt["successor"].get("session") != owner or not owner.strip()
            or receipt.get("successor_acknowledgment") is not None
            or receipt.get("branch_history_digest") != expected_branch_history_digest
            or not isinstance(predecessor, dict) or predecessor.get("path") != str(canonical)
            or predecessor.get("branch") != branch or predecessor.get("generation") != generation
            or predecessor.get("owner") == owner
            or not _valid_authority_timestamp(predecessor.get("expires_at"))
            or predecessor["expires_at"] > pending_at or pending_at + 1 > timestamp):
        raise WorktreeLifecycleError("operator decision does not bind the predecessor and successor")
    observed = receipt.get("candidate")
    registration = receipt.get("registration")
    try:
        predecessor_digest = hashlib.sha256(json.dumps(predecessor, sort_keys=True).encode()).hexdigest()
        tree = git_hygiene.run_git(["-C", str(canonical), "rev-parse", "--verify", "HEAD^{tree}"], cwd)
    except (OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError) as exc:
        raise WorktreeLifecycleError("operator predecessor or candidate is invalid") from exc
    if (not isinstance(observed, dict) or not isinstance(registration, dict)
            or observed.get("path") != str(canonical) or observed.get("branch") != branch
            or observed.get("generation") != generation or observed.get("head") != receipt.get("unpublished_candidate_head")
            or observed.get("tree") != tree
            or ("dirty_candidate" not in receipt and observed.get("status_digest") != hashlib.sha256(b"").hexdigest())
            or registration.get("history_digest") != predecessor_digest
            or any(registration.get(k) != predecessor.get(k) for k in ("path", "branch", "generation", "owner"))):
        raise WorktreeLifecycleError("operator observation differs from predecessor or candidate")
    candidate = _operator_candidate(cwd, worktree=canonical, receipt=receipt, base_sha=base_sha,
                                    observed_at=timestamp)
    pending = {"issue": issue, "pending_comment_id": pending_comment["id"], "pending_digest": digest,
               "predecessor": predecessor, "branch_history_digest": expected_branch_history_digest,
               "candidate_readback": candidate}
    record = register_worktree(cwd, worktree=canonical, owner=owner, ttl_seconds=ttl_seconds,
                               now=now, expected_branch_history_digest=expected_branch_history_digest,
                               _operator_pending=pending, _operator_before_write=before_write)
    proof = record["operator_registration"]
    return {"successor_registration": {"path": str(canonical), "branch": branch, "owner": owner,
            "generation": generation, "epoch": proof["epoch"], "observed_at": proof["registration_read_at"]},
            "candidate_readback": candidate}


def begin_operator_ack(cwd: Path, *, worktree: Path, owner: str, issue: int,
                       pending_comment: dict[str, Any], workspace_root: Path,
                       pr: int | None = None, now: float | None = None,
                       before_write: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Record the sole ACK POST attempt before any external write.

    A committed intent is never permission to retry a POST: after an unknown
    outcome the controller must search for the unique attempt-bound ACK.
    """
    pending, pending_at, pending_digest = _transfer_comment(
        pending_comment, issue=issue, pr=pr, receipt_key="operator_reconciliation.v1")
    _screen_transfer_workspace(cwd, worktree, workspace_root)
    registry = _default_registry_path(cwd)
    requested, snapshot = _lifecycle_update_snapshot(registry, worktree=worktree, owner=owner,
                         statuses={"active"}, error="active successor registration is required", operator=True)
    proof = snapshot.get("operator_registration")
    if (not isinstance(proof, dict) or proof.get("state") != "prepared"
            or "ack_intent" in proof or proof.get("issue") != issue
            or proof.get("pending_comment_id") != pending_comment["id"]
            or proof.get("pending_digest") != pending_digest
            or not isinstance(proof.get("predecessor"), dict)
            or not isinstance(proof.get("branch_history_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["branch_history_digest"])
            or not _valid_generation(proof.get("epoch"))
            or not _valid_authority_timestamp(proof.get("authority_since"))
            or not _valid_authority_timestamp(proof.get("registration_read_at"))):
        raise WorktreeLifecycleError("operator ACK intent already exists or preparation changed")
    candidate = proof.get("candidate_readback")
    if (not isinstance(candidate, dict) or not isinstance(candidate.get("base_sha"), str)
            or not _valid_authority_timestamp(candidate.get("observed_at"))):
        raise WorktreeLifecycleError("operator candidate readback is invalid")
    canonical, branch = _worktree_identity(cwd, worktree)
    generation = _worktree_generation(cwd, canonical, create=False)
    readback = _operator_candidate(cwd, worktree=canonical, receipt=pending,
                  base_sha=candidate["base_sha"], observed_at=candidate["observed_at"], verify_base_ref=False)
    if canonical != requested or readback != candidate:
        raise WorktreeLifecycleError("operator candidate changed before ACK intent")
    with _locked_operator_registry(registry) as payload:
        if before_write is not None:
            before_write(payload)
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        prior_history = dict(payload["worktrees"])
        prior_history[str(canonical)] = proof["predecessor"]
        if (not _valid_authority_timestamp(timestamp) or record != snapshot
                or _operator_branch_history_digest(prior_history, branch=branch, worktree=canonical) != proof["branch_history_digest"]
                or not isinstance(record, dict) or record.get("status") != "active"
                or record.get("registration_epoch") != proof["epoch"] or record.get("generation") != generation
                or record.get("branch") != branch or record.get("authority_since") != proof["authority_since"]
                or not _valid_authority_timestamp(record.get("expires_at"))
                or not _valid_authority_timestamp(record.get("heartbeat_at"))
                or timestamp < max(record["heartbeat_at"], proof["registration_read_at"], pending_at + 1)
                or timestamp >= record["expires_at"]):
            raise WorktreeLifecycleError("operator successor epoch changed before ACK intent")
        intent = {"attempt_id": uuid.uuid4().hex, "intent_at": timestamp}
        record["operator_registration"] = {**proof, "ack_intent": intent}
        return dict(intent)


def pin_operator_registration(cwd: Path, *, worktree: Path, owner: str, issue: int,
                              pending_comment: dict[str, Any], ack_comment: dict[str, Any],
                              workspace_root: Path, pr: int | None = None,
                              now: float | None = None,
                              before_write: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Pin a separate authenticated operator ACK in the same successor epoch."""
    pending, pending_at, pending_digest = _transfer_comment(
        pending_comment, issue=issue, pr=pr, receipt_key="operator_reconciliation.v1")
    receipt, ack_at, ack_digest = _transfer_comment(
        ack_comment, issue=issue, pr=pr, receipt_key="operator_reconciliation.v1")
    _screen_transfer_workspace(cwd, worktree, workspace_root)
    registry = _default_registry_path(cwd)
    requested, snapshot = _lifecycle_update_snapshot(registry, worktree=worktree, owner=owner,
                         statuses={"active"}, error="active successor registration is required", operator=True)
    proof = snapshot.get("operator_registration")
    if (not isinstance(proof, dict) or proof.get("state") not in {"prepared", "pinned"}
            or not isinstance(proof.get("predecessor"), dict)
            or not isinstance(proof.get("branch_history_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["branch_history_digest"])
            or not _valid_generation(proof.get("epoch"))
            or not _valid_authority_timestamp(proof.get("registration_read_at"))
            or not _valid_authority_timestamp(proof.get("authority_since"))):
        raise WorktreeLifecycleError("operator registration is unavailable")
    candidate = proof.get("candidate_readback")
    if (not isinstance(candidate, dict) or not isinstance(candidate.get("base_sha"), str)
            or not _valid_authority_timestamp(candidate.get("observed_at"))):
        raise WorktreeLifecycleError("operator candidate readback is invalid")
    expected = {"path": str(requested), "branch": snapshot.get("branch"), "owner": owner,
                "generation": snapshot.get("generation"), "epoch": proof.get("epoch"),
                "observed_at": proof.get("registration_read_at")}
    ack = receipt.get("successor_acknowledgment")
    intent = proof.get("ack_intent")
    if (not isinstance(intent, dict) or set(intent) != {"attempt_id", "intent_at"}
            or not _valid_generation(intent.get("attempt_id"))
            or not _valid_authority_timestamp(intent.get("intent_at"))
            or intent["intent_at"] < proof["registration_read_at"]
            or ack_at <= intent["intent_at"]
            or proof.get("issue") != issue or proof.get("pending_comment_id") != pending_comment["id"]
            or proof.get("pending_digest") != pending_digest or ack_comment["id"] == pending_comment["id"]
            or pending_at + 1 > ack_at or pending != {k: v for k, v in receipt.items() if k != "successor_acknowledgment"}
            or not isinstance(ack, dict) or ack.get("successor_registration") != expected
            or ack.get("ack_attempt_id") != intent["attempt_id"]
            or ack.get("candidate_readback") != candidate
            or ack_at <= max(proof["registration_read_at"], candidate["observed_at"])):
        raise WorktreeLifecycleError("operator acknowledgment differs from prepared readbacks")
    canonical, branch = _worktree_identity(cwd, worktree)
    generation = _worktree_generation(cwd, canonical, create=False)
    current_candidate = _operator_candidate(cwd, worktree=canonical, receipt=pending,
                         base_sha=candidate["base_sha"], observed_at=candidate["observed_at"], verify_base_ref=False)
    if canonical != requested or current_candidate != candidate:
        raise WorktreeLifecycleError("operator candidate changed before pin")
    with _locked_operator_registry(registry) as payload:
        if before_write is not None:
            before_write(payload)
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        prior_history = dict(payload["worktrees"])
        prior_history[str(canonical)] = proof["predecessor"]
        if (record != snapshot or _operator_branch_history_digest(prior_history, branch=branch, worktree=canonical) != proof["branch_history_digest"]
                or not isinstance(record, dict) or record.get("status") != "active"
                or record.get("registration_epoch") != proof["epoch"] or record.get("generation") != generation
                or record.get("branch") != branch or record.get("authority_since") != proof["authority_since"]
                or not _valid_authority_timestamp(record.get("expires_at"))
                or not _valid_authority_timestamp(record.get("heartbeat_at")) or timestamp < record["heartbeat_at"]
                or timestamp >= record["expires_at"] or ack_at + 1 > timestamp
                or ack_at + 1 > record["expires_at"]):
            raise WorktreeLifecycleError("operator successor epoch changed before pin")
        if proof["state"] == "pinned":
            if (proof.get("ack_comment_id") != ack_comment["id"] or proof.get("ack_digest") != ack_digest
                    or proof.get("ack_at") != ack_at):
                raise WorktreeLifecycleError("operator pin cannot be replaced")
            return dict(proof)
        pinned = {**proof, "state": "pinned", "ack_comment_id": ack_comment["id"],
                  "ack_digest": ack_digest, "ack_at": ack_at, "verified_through": timestamp}
        record["operator_registration"] = pinned
        _validate_authority_record(str(canonical), record)
        return dict(pinned)


def register_worktree(
    cwd: Path,
    *,
    worktree: Path,
    owner: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    registry_path: Path | None = None,
    now: float | None = None,
    expected_branch_history_digest: str | None = None,
    _operator_pending: dict[str, Any] | None = None,
    _operator_before_write: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Register a worktree; an optional exact comparison does not grant authority."""
    if not owner.strip() or ttl_seconds < 1:
        raise WorktreeLifecycleError("owner and positive ttl are required")
    if (expected_branch_history_digest is not None
            and not re.fullmatch(r"[0-9a-f]{64}", expected_branch_history_digest)):
        raise WorktreeLifecycleError("expected branch history digest is invalid")
    timestamp = time.time() if now is None else now
    path = (_default_registry_path(cwd) if _operator_pending is not None
            else _canonical(registry_path or _default_registry_path(cwd)))
    requested = _canonical(worktree)
    initial_lock = _locked_existing_registry(path) if _operator_pending is not None else _registry_lock(path)
    with initial_lock as initial_reader:
        if _operator_pending is not None:
            if initial_reader is None:
                raise WorktreeLifecycleError("operator registry reader is unavailable")
            initial_payload = initial_reader(path)
        else:
            initial_payload = _read_registry(path)
        _assert_no_missing_preserved_path_alias(
            initial_payload["worktrees"], requested
        )
        initial = initial_payload["worktrees"].get(str(requested))
        initial_record = dict(initial) if isinstance(initial, dict) else None
        _assert_registration_available(initial_record, owner=owner, now=timestamp)

    # Git subprocesses and generation-marker IO can be arbitrarily slow. Keep
    # them outside the shared registry lock, then compare the target record to
    # the snapshot again at the atomic write boundary below.
    canonical, branch = _worktree_identity(cwd, worktree)
    if canonical != requested:
        raise WorktreeLifecycleError("worktree identity changed before lifecycle write")
    if initial_record is not None and initial_record.get("branch") != branch:
        raise WorktreeLifecycleError(
            "worktree path retains another branch's ownership history; "
            "move the checkout to a replacement path and register it, or reconcile the existing lifecycle record"
        )
    generation = _worktree_generation(cwd, canonical, create=True)
    write_lock = _locked_operator_registry(path) if _operator_pending is not None else _locked_registry(path)
    with write_lock as payload:
        if _operator_before_write is not None:
            if _operator_pending is None:
                raise WorktreeLifecycleError("operator write check requires operator registration")
            _operator_before_write(payload)
        # Git and marker reads can block past expiry. Establish continuity at
        # the actual registry write, not at the earlier optimistic snapshot.
        timestamp = time.time() if now is None else now
        worktrees = payload["worktrees"]
        observed_history = (_operator_branch_history_digest(worktrees, branch=branch, worktree=canonical)
                            if _operator_pending is not None else
                            _branch_history_digest(worktrees, branch)) if expected_branch_history_digest is not None else None
        if (expected_branch_history_digest is not None
                and observed_history != expected_branch_history_digest):
            raise WorktreeLifecycleError("observed branch history changed before registration")
        _assert_no_missing_preserved_path_alias(worktrees, canonical)
        existing = worktrees.get(str(canonical))
        current_record = dict(existing) if isinstance(existing, dict) else None
        _assert_registration_available(current_record, owner=owner, now=timestamp)
        if current_record != initial_record:
            raise WorktreeLifecycleError(
                "worktree lifecycle registration changed before commit"
            )
        if current_record is not None and current_record.get("branch") != branch:
            raise WorktreeLifecycleError(
                "worktree path retains another branch's ownership history; "
                "move the checkout to a replacement path and register it, or reconcile the existing lifecycle record"
            )
        if (current_record is not None and _valid_authority_timestamp(current_record.get("heartbeat_at"))
                and timestamp < current_record["heartbeat_at"]):
            raise WorktreeLifecycleError("worktree lifecycle clock moved backwards")
        prior_bindings = _carried_prior_bindings(
            current_record, new_branch=branch, timestamp=timestamp
        )
        same_identity = (current_record is not None and current_record.get("owner") == owner
                         and current_record.get("branch") == branch
                         and current_record.get("generation") == generation)
        continuous = (current_record is not None and same_identity and current_record.get("status") == "active"
                      and _valid_authority_timestamp(current_record.get("expires_at"))
                      and timestamp < current_record["expires_at"]
                      and _valid_authority_timestamp(current_record.get("authority_since"))
                      and _valid_generation(current_record.get("registration_epoch")))
        # The immediate predecessor is the latest ended ownership of this branch,
        # however it ended. Expiry and completion are not releases: their
        # snapshots carry no release time, so they can never satisfy a handoff,
        # and a returning earlier session cannot erase the later owner's anchor.
        # The branch can have moved paths, so the choice is made under the same
        # registry lock as this registration.
        history = []
        for key, row in worktrees.items():
            if isinstance(row, dict) and row.get("branch") == branch:
                _validate_authority_record(key, row, allow_prepared_operator=True)
                if row.get("status") in ("active", "released", "complete", "removal_pending", "removed", "missing_preserved"):
                    history.append(row)
        ended = [row for row in history if row["expires_at"] <= timestamp]
        ended.sort(key=lambda row: row["expires_at"], reverse=True)
        predecessor = None if continuous else (ended[0] if ended else None)
        if (not continuous and isinstance(predecessor, dict)
                and "operator_registration" in predecessor):
            raise WorktreeLifecycleError("operator registration requires lineage reconciliation")
        same_owner = (current_record is not None and same_identity and (predecessor is None or
                      (predecessor.get("path") == str(canonical)
                       and predecessor.get("registered_at") == current_record.get("registered_at"))))
        tied = predecessor is not None and len(ended) > 1 and ended[0]["expires_at"] == ended[1]["expires_at"]
        if tied:
            raise WorktreeLifecycleError("ambiguous ended lifecycle predecessors; reconcile the registry")
        record: dict[str, Any] = {
            "path": str(canonical),
            "branch": branch,
            "generation": generation,
            "owner": owner,
            "status": "active",
            "registered_at": timestamp,
            "heartbeat_at": timestamp,
            "expires_at": timestamp + ttl_seconds,
            "authority_since": current_record["authority_since"] if continuous and current_record is not None else timestamp,
            "registration_epoch": current_record["registration_epoch"] if continuous and current_record is not None else uuid.uuid4().hex,
            "owner_since": (current_record.get("owner_since", current_record["registered_at"])
                            if same_owner and current_record is not None else timestamp),
        }
        if same_owner and current_record is not None:
            if "prior_owner" in current_record:
                record["prior_owner"] = current_record["prior_owner"]
            if "previous_registration" in current_record:
                record["previous_registration"] = current_record["previous_registration"]
            if "transfer_registration" in current_record:
                record["transfer_registration"] = current_record["transfer_registration"]
            if "operator_registration" in current_record:
                record["operator_registration"] = current_record["operator_registration"]
        elif predecessor is not None and predecessor.get("owner") == owner:
            if "prior_owner" in predecessor:
                record["prior_owner"] = predecessor["prior_owner"]
            if "transfer_registration" in predecessor:
                record["transfer_registration"] = predecessor["transfer_registration"]
            record["previous_registration"] = {key: predecessor.get(key) for key in (
                "path", "branch", "generation", "owner", "registered_at",
                "authority_since", "authority_until", "released_at")}
            if (isinstance(predecessor.get("previous_registration"), dict)
                    and predecessor["previous_registration"].get("owner") == owner):
                record["previous_registration"]["previous_registration"] = predecessor["previous_registration"]
        elif predecessor is not None:
            # Capture only fields needed to bind a transfer, including the
            # validity window recorded before release shortened expires_at.
            # An owner that expired or completed keeps a null release time.
            predecessor_snapshot: dict[str, Any] = {key: predecessor.get(key) for key in (
                "path", "branch", "generation", "owner", "registered_at",
                "authority_since", "authority_until", "released_at")}
            terminal = predecessor.get("status")
            if terminal == "removal_pending":
                terminal = predecessor.get("removal_pending_from_status")
            if (terminal not in ("released", "removed")
                    or predecessor.get("released_at") != predecessor.get("expires_at")
                    or (_valid_authority_timestamp(predecessor.get("complete_at"))
                        and predecessor["complete_at"] >= predecessor["expires_at"])):
                predecessor_snapshot["released_at"] = None
            if "transfer_registration" in predecessor:
                predecessor_snapshot["transfer_registration"] = predecessor["transfer_registration"]
                previous = predecessor.get("previous_registration")
                if isinstance(previous, dict) and previous.get("owner") == predecessor.get("owner"):
                    predecessor_snapshot["previous_registration"] = previous
            elif "prior_owner" in predecessor:
                # A null anchor records an unknown earlier transfer without
                # inventing proof when this row is overwritten by a new owner.
                predecessor_snapshot["transfer_registration"] = None
            record["prior_owner"] = predecessor_snapshot
            record["previous_registration"] = {key: predecessor.get(key) for key in (
                "path", "branch", "generation", "owner", "registered_at",
                "authority_since", "authority_until", "released_at")}
            record["previous_registration"]["released_at"] = predecessor_snapshot["released_at"]
        if prior_bindings:
            record["prior_bindings"] = prior_bindings
        if _operator_pending is not None:
            if (expected_branch_history_digest is None or continuous or same_owner
                    or predecessor != current_record or predecessor != _operator_pending.get("predecessor")
                    or predecessor is None or predecessor.get("status") != "active"
                    or predecessor.get("expires_at", timestamp + 1) > timestamp
                    or predecessor.get("generation") != generation
                    or any(k in predecessor for k in ("prior_owner", "previous_registration", "transfer_registration", "operator_registration"))):
                raise WorktreeLifecycleError("operator predecessor changed or is ineligible")
            record["operator_registration"] = {
                **_operator_pending, "state": "prepared", "epoch": record["registration_epoch"],
                "authority_since": record["authority_since"], "registration_read_at": timestamp,
            }
        _validate_authority_record(str(canonical), record, allow_prepared_operator=_operator_pending is not None)
        worktrees[str(canonical)] = record
        return dict(record)


def heartbeat_worktree(
    cwd: Path,
    *,
    worktree: Path,
    owner: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    registry_path: Path | None = None,
    now: float | None = None,
    allow_prepared_operator: bool = False,
) -> dict[str, Any]:
    if ttl_seconds < 1:
        raise WorktreeLifecycleError("positive ttl is required")
    timestamp = time.time() if now is None else now
    path = _canonical(registry_path or _default_registry_path(cwd))
    requested, snapshot = _lifecycle_update_snapshot(
        path,
        worktree=worktree,
        owner=owner,
        statuses={"active"},
        error="active matching lifecycle registration is required",
    )
    canonical, branch = _worktree_identity(cwd, worktree)
    if canonical != requested:
        raise WorktreeLifecycleError("active matching lifecycle registration is required")
    recorded_generation = snapshot.get("generation")
    generation = _worktree_generation(
        cwd,
        canonical,
        create=recorded_generation is None,
    )
    with _locked_registry(path) as payload:
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        if (
            not isinstance(record, dict)
            or record != snapshot
            or record.get("owner") != owner
            or record.get("branch") != branch
            or record.get("status") != "active"
        ):
            raise WorktreeLifecycleError("active matching lifecycle registration is required")
        if recorded_generation is not None and recorded_generation != generation:
            raise WorktreeLifecycleError("active matching lifecycle registration is required")
        if (not _valid_authority_timestamp(record.get("heartbeat_at"))
                or timestamp < record["heartbeat_at"]):
            raise WorktreeLifecycleError("worktree lifecycle clock moved backwards")
        if not (allow_prepared_operator and isinstance(record.get("operator_registration"), dict)
                and record["operator_registration"].get("state") == "prepared"):
            assert_operator_registration_pinned(record)
        if ("operator_registration" in record and
                (not _valid_authority_timestamp(record.get("expires_at"))
                 or timestamp >= record["expires_at"]
                 or not isinstance(record["operator_registration"], dict)
                 or record["operator_registration"].get("epoch") != record.get("registration_epoch")
                 or record["operator_registration"].get("authority_since") != record.get("authority_since"))):
            raise WorktreeLifecycleError("operator registration epoch cannot be revived")
        if (not _valid_authority_timestamp(record.get("expires_at"))
                or timestamp >= record["expires_at"]
                or not _valid_authority_timestamp(record.get("authority_since"))
                or not _valid_generation(record.get("registration_epoch"))):
            # A late heartbeat may revive an owner, but cannot prove that it
            # remained continuously authoritative during the expired gap.
            record["authority_since"] = timestamp
            record["registration_epoch"] = uuid.uuid4().hex
        record["generation"] = generation
        record["heartbeat_at"] = timestamp
        record["expires_at"] = timestamp + ttl_seconds
        return dict(record)


def _finish_worktree(
    cwd: Path,
    *,
    worktree: Path,
    owner: str,
    status: str,
    registry_path: Path | None,
    now: float | None,
) -> dict[str, Any]:
    timestamp = time.time() if now is None else now
    path = _canonical(registry_path or _default_registry_path(cwd))
    requested, snapshot = _lifecycle_update_snapshot(
        path,
        worktree=worktree,
        owner=owner,
        statuses={"active", "released", "complete"},
        error="matching lifecycle registration is required",
    )
    canonical, branch = _worktree_identity(cwd, worktree)
    if canonical != requested:
        raise WorktreeLifecycleError("matching lifecycle registration is required")
    recorded_generation = snapshot.get("generation")
    generation = _worktree_generation(
        cwd,
        canonical,
        create=recorded_generation is None,
    )
    with _locked_registry(path) as payload:
        timestamp = time.time() if now is None else now
        record = payload["worktrees"].get(str(canonical))
        if (
            not isinstance(record, dict)
            or record != snapshot
            or record.get("owner") != owner
            or record.get("branch") != branch
            or record.get("status") not in {"active", "released", "complete"}
        ):
            raise WorktreeLifecycleError("matching lifecycle registration is required")
        assert_operator_registration_pinned(record)
        if recorded_generation is not None and recorded_generation != generation:
            raise WorktreeLifecycleError("matching lifecycle registration is required")
        if (not _valid_authority_timestamp(record.get("heartbeat_at"))
                or timestamp < record["heartbeat_at"]):
            raise WorktreeLifecycleError("worktree lifecycle clock moved backwards")
        if record.get("status") == "active":
            expiry = record.get("expires_at")
            record["authority_until"] = min(expiry, timestamp) if _valid_authority_timestamp(expiry) else None
        record["generation"] = generation
        record["status"] = status
        record[f"{status}_at"] = timestamp
        record["expires_at"] = timestamp
        return dict(record)


def preserve_missing_worktree(
    cwd: Path,
    *,
    worktree: Path,
    branch: str,
    generation: str,
    owner: str,
    disposition: str,
    registry_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Record an explicit branch-preserving disposition for one lost checkout."""

    if (
        not owner
        or owner != owner.strip()
        or not branch
        or branch != branch.strip()
        or not _valid_generation(generation)
        or disposition != "retain-branch"
    ):
        raise WorktreeLifecycleError("exact missing-worktree disposition is required")
    if git_hygiene.run_git_result(
        ["check-ref-format", f"refs/heads/{branch}"], cwd
    ).returncode != 0:
        raise WorktreeLifecycleError("missing-worktree branch identity is invalid")

    registry = _canonical(registry_path or _default_registry_path(cwd))
    requested = _canonical(worktree)
    key = str(requested)
    with _registry_lock(registry):
        payload = _read_registry(registry)
        value = payload["worktrees"].get(key)
        snapshot = dict(value) if isinstance(value, dict) else None
        if snapshot is None:
            raise WorktreeLifecycleError("matching lifecycle registration is required")
        validated = _validate_authority_record(key, snapshot)
        if (
            validated.get("owner") != owner
            or validated.get("branch") != branch
            or validated.get("generation") != generation
        ):
            raise WorktreeLifecycleError("missing-worktree lifecycle identity changed")
        if validated.get("status") == "missing_preserved":
            if validated.get("missing_preserved_disposition") != disposition:
                raise WorktreeLifecycleError("missing-worktree disposition changed")
            return dict(
                _validate_missing_preserved_binding(cwd, key, validated)
            )
        if validated.get("status") != "active":
            raise WorktreeLifecycleError("expired active lifecycle registration is required")

    initial_now = time.time() if now is None else now
    if not _valid_authority_timestamp(initial_now):
        raise WorktreeLifecycleError("missing-worktree disposition time is invalid")
    initial_expiry = validated.get("expires_at")
    if not _valid_authority_timestamp(initial_expiry) or initial_expiry > initial_now:
        raise WorktreeLifecycleError("active lifecycle registration has not expired")
    if os.path.lexists(requested):
        raise WorktreeLifecycleError("missing-worktree path was recreated")
    _assert_worktree_path_not_registered(cwd, requested)
    branch_head = git_hygiene.run_git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd
    )
    if not re.fullmatch(r"[0-9a-f]{40,64}", branch_head):
        raise WorktreeLifecycleError("missing-worktree branch head is invalid")

    with _registry_lock(registry):
        payload = _read_registry(registry)
        current = payload["worktrees"].get(key)
        if not isinstance(current, dict) or current != snapshot:
            raise WorktreeLifecycleError("missing-worktree lifecycle authority changed")
        validated = _validate_authority_record(key, current)
        final_now = time.time() if now is None else now
        if not _valid_authority_timestamp(final_now):
            raise WorktreeLifecycleError("missing-worktree disposition time is invalid")
        if (
            validated.get("status") != "active"
            or validated.get("owner") != owner
            or validated.get("branch") != branch
            or validated.get("generation") != generation
            or not _valid_authority_timestamp(validated.get("expires_at"))
            or cast(float, validated["expires_at"]) > final_now
        ):
            raise WorktreeLifecycleError("expired active lifecycle registration is required")
        with _reserve_absent_worktree_path(cwd, requested):
            current_branch_head = git_hygiene.run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd
            )
            if current_branch_head != branch_head:
                raise WorktreeLifecycleError("missing-worktree branch head changed")
            updated = dict(current)
            updated["status"] = "missing_preserved"
            updated["missing_preserved_at"] = final_now
            updated["missing_preserved_by"] = owner
            updated["missing_preserved_disposition"] = disposition
            updated["missing_preserved_branch_head"] = branch_head
            payload["worktrees"][key] = updated
            _write_registry(registry, payload)
            readback = _read_registry(registry)["worktrees"].get(key)
            if readback != updated:
                raise WorktreeLifecycleError(
                    "missing-worktree disposition readback changed"
                )
            final_branch_head = git_hygiene.run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd
            )
            if final_branch_head != branch_head:
                raise WorktreeLifecycleError(
                    "missing-worktree branch head changed during disposition"
                )
            return dict(updated)


def release_worktree(
    cwd: Path,
    *,
    worktree: Path,
    owner: str,
    registry_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    return _finish_worktree(
        cwd,
        worktree=worktree,
        owner=owner,
        status="released",
        registry_path=registry_path,
        now=now,
    )


def complete_worktree(
    cwd: Path,
    *,
    worktree: Path,
    owner: str,
    registry_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    return _finish_worktree(
        cwd,
        worktree=worktree,
        owner=owner,
        status="complete",
        registry_path=registry_path,
        now=now,
    )


def janitor_report(
    cwd: Path,
    *,
    registry_path: Path | None = None,
    pr_states: dict[str, dict[str, Any]] | None = None,
    active_leases: list[dict[str, Any]] | None = None,
    stale_after_days: int = 14,
    now: float | None = None,
) -> dict[str, Any]:
    records = _bind_live_generations(
        cwd,
        load_lifecycle_records(cwd, registry_path=registry_path),
    )
    report = git_hygiene.build_janitor_plan(
        cwd,
        active_leases=active_leases,
        stale_after_days=stale_after_days,
        pr_states=pr_states,
        lifecycle_records=records,
        now=now,
    )
    report["mode"] = "report-only"
    report["lifecycle_registry"] = str(
        _canonical(registry_path or _default_registry_path(cwd))
    )
    return report


def janitor_apply(
    cwd: Path,
    *,
    registry_path: Path | None = None,
    pr_states: dict[str, dict[str, Any]] | None,
    lease_path: Path,
    stale_after_days: int = 14,
    target_worktree: Path | None = None,
    target_generation: str | None = None,
) -> dict[str, Any]:
    if (target_worktree is None) != (target_generation is None):
        raise WorktreeLifecycleError(
            "targeted cleanup requires both worktree path and lifecycle generation"
        )
    if target_generation is not None and not _valid_generation(target_generation):
        raise WorktreeLifecycleError("targeted cleanup generation is invalid")
    path = _canonical(registry_path or _default_registry_path(cwd))
    if not path.exists():
        # Absence is not "nothing was ever registered": the registry is the only
        # durable path->branch association behind a removed checkout, so losing
        # it (operator cleanup, fresh clone, `.git` surgery) would silently
        # reclassify a tombstoned branch as an ordinary cleanup candidate and
        # delete it while its former path is leased. A corrupt registry already
        # fails closed in `_read_registry`; absence must fail closed too rather
        # than authorize destruction from unknown lifecycle state.
        raise WorktreeLifecycleError("worktree lifecycle registry is missing")
    _reconcile_removed_generations(cwd, path)
    records = _bind_live_generations(cwd, _locked_lifecycle_snapshot(path))
    target_path: str | None = None
    target_branch: str | None = None
    if target_worktree is not None:
        target = _canonical(target_worktree)
        record = records.get(str(target))
        if (
            not isinstance(record, dict)
            or record.get("generation") != target_generation
        ):
            raise WorktreeLifecycleError(
                "targeted cleanup lifecycle generation does not match"
            )
        target_path = str(target)
        if record.get("status") == "removed":
            branch = record.get("branch")
            if not isinstance(branch, str) or not branch:
                raise WorktreeLifecycleError(
                    "targeted cleanup removed lifecycle binding is invalid"
                )
            if target.exists():
                raise WorktreeLifecycleError("targeted cleanup worktree was recreated")
            target_branch = branch
        elif record.get("status") not in {"active", "released", "complete"}:
            raise WorktreeLifecycleError(
                "targeted cleanup lifecycle generation does not match"
            )
    return git_hygiene.janitor_apply(
        cwd,
        active_lease_loader=lambda: _load_active_lease_snapshot(lease_path),
        lifecycle_authority_guard=lambda targets: _locked_lifecycle_authority(
            cwd,
            path,
            targets,
        ),
        stale_after_days=stale_after_days,
        pr_states=pr_states,
        lifecycle_records=records,
        target_worktree=target_path,
        target_branch=target_branch,
        branch_lifecycle_authority_guard=(
            (
                lambda target: _locked_removed_generation_branch_authority(
                    cwd,
                    path,
                    worktree=str(target["path"]),
                    branch=str(target["branch"]),
                    generation=cast(str, target_generation),
                )
            )
            if target_branch is not None
            else None
        ),
    )


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _load_active_lease_snapshot(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise WorktreeLifecycleError("active lease snapshot is invalid") from exc
    if not isinstance(payload, list) or any(
        not isinstance(item, dict) for item in payload
    ):
        raise WorktreeLifecycleError("active lease snapshot is invalid")
    return [dict(item) for item in payload]


def _read_github_transfer_comment(comment_id: int, *, cwd: Path) -> dict[str, Any]:
    """Read the authenticated host comment without passing credentials to a worker."""
    if comment_id < 1:
        raise WorktreeLifecycleError("handoff comment identity is invalid")
    try:
        identity = subprocess.run(["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"],
                                  cwd=cwd, capture_output=True, text=True, timeout=30, check=False)
        result = subprocess.run(["gh", "api", "--hostname", "github.com",
                                 f"repos/RasmusTho/agentic-pkm-mvp/issues/comments/{comment_id}"],
                                cwd=cwd, capture_output=True, text=True, timeout=30, check=False)
        value = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise WorktreeLifecycleError("authenticated handoff comment readback is unavailable") from exc
    if identity.returncode or identity.stdout.strip() != "RasmusTho" or not isinstance(value, dict) or value.get("id") != comment_id:
        raise WorktreeLifecycleError("authenticated handoff comment readback is unavailable")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--registry-file")
    parser.add_argument("--lease-file")
    subparsers = parser.add_subparsers(dest="command", required=True)
    operation = subparsers.add_parser("recovery-report", help="read-only exact-candidate recovery inventory; no ownership transfer")
    operation.add_argument("--worktree", required=True)
    operation.add_argument("--owner", required=True)
    operation.add_argument("--branch", required=True)
    operation.add_argument("--generation", required=True)
    operation.add_argument("--expected-head", required=True)
    operation.add_argument("--snapshot-root", required=True)
    for command in ("register", "heartbeat"):
        operation = subparsers.add_parser(command)
        operation.add_argument("--worktree", required=True)
        operation.add_argument("--owner", required=True)
        operation.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    for command in ("release", "complete"):
        operation = subparsers.add_parser(command)
        operation.add_argument("--worktree", required=True)
        operation.add_argument("--owner", required=True)
    for command in ("prepare-transfer", "pin-transfer"):
        operation = subparsers.add_parser(command)
        operation.add_argument("--worktree", required=True)
        operation.add_argument("--owner", required=True)
        operation.add_argument("--workspace-root", required=True)
        operation.add_argument("--issue", required=True, type=int)
        operation.add_argument("--pr", type=int)
        operation.add_argument("--pending-comment-id", required=True, type=int)
        if command == "prepare-transfer":
            operation.add_argument("--base-sha", required=True)
        else:
            operation.add_argument("--ack-comment-id", required=True, type=int)
    operation = subparsers.add_parser("preserve-missing")
    operation.add_argument("--worktree", required=True)
    operation.add_argument("--branch", required=True)
    operation.add_argument("--generation", required=True)
    operation.add_argument("--owner", required=True)
    operation.add_argument(
        "--disposition",
        choices=("retain-branch",),
        required=True,
    )
    for command in ("report", "janitor"):
        operation = subparsers.add_parser(command)
        operation.add_argument("--mode", choices=("report", "apply"), default="report")
        operation.add_argument("--stale-after-days", type=int, default=14)
        operation.add_argument("--pr-state-file")
        operation.add_argument("--target-worktree")
        operation.add_argument("--target-generation")

    args = parser.parse_args(argv)
    try:
        recovery = args.command == "recovery-report"
        if recovery and (args.registry_file or args.lease_file):
            raise WorktreeLifecycleError("recovery report uses only the existing repository registry")
        cwd = Path(args.cwd).absolute() if recovery else _canonical(Path(args.cwd))
        registry_path = _canonical(Path(args.registry_file)) if args.registry_file else None
        lease_path = (
            _canonical(Path(args.lease_file)) if args.lease_file else None
        )
        if recovery:
            result = recovery_report(cwd, worktree=Path(args.worktree), owner=args.owner,
                                     branch=args.branch, generation=args.generation, expected_head=args.expected_head,
                                     snapshot_root=Path(args.snapshot_root))
        elif args.command == "register":
            result = register_worktree(
                cwd,
                worktree=Path(args.worktree),
                owner=args.owner,
                ttl_seconds=args.ttl_seconds,
                registry_path=registry_path,
            )
        elif args.command == "heartbeat":
            result = heartbeat_worktree(
                cwd,
                worktree=Path(args.worktree),
                owner=args.owner,
                ttl_seconds=args.ttl_seconds,
                registry_path=registry_path,
            )
        elif args.command == "release":
            result = release_worktree(
                cwd,
                worktree=Path(args.worktree),
                owner=args.owner,
                registry_path=registry_path,
            )
        elif args.command == "complete":
            result = complete_worktree(
                cwd,
                worktree=Path(args.worktree),
                owner=args.owner,
                registry_path=registry_path,
            )
        elif args.command in {"prepare-transfer", "pin-transfer"}:
            if args.issue < 1 or (args.pr is not None and args.pr < 1):
                raise WorktreeLifecycleError("handoff issue or PR identity is invalid")
            pending_comment = _read_github_transfer_comment(args.pending_comment_id, cwd=cwd)
            if args.command == "prepare-transfer":
                result = prepare_transfer_registration(cwd, worktree=Path(args.worktree), owner=args.owner,
                         issue=args.issue, pr=args.pr, pending_comment=pending_comment,
                         base_sha=args.base_sha, workspace_root=Path(args.workspace_root), registry_path=registry_path)
            else:
                ack_comment = _read_github_transfer_comment(args.ack_comment_id, cwd=cwd)
                result = pin_transfer_registration(cwd, worktree=Path(args.worktree), owner=args.owner,
                         issue=args.issue, pr=args.pr, pending_comment=pending_comment,
                         ack_comment=ack_comment, workspace_root=Path(args.workspace_root), registry_path=registry_path)
        elif args.command == "preserve-missing":
            result = preserve_missing_worktree(
                cwd,
                worktree=Path(args.worktree),
                branch=args.branch,
                generation=args.generation,
                owner=args.owner,
                disposition=args.disposition,
                registry_path=registry_path,
            )
        else:
            if (args.mode == "apply" and not (args.target_worktree and args.target_generation)) or (
                bool(args.target_worktree) != bool(args.target_generation)
            ):
                raise WorktreeLifecycleError(
                    "targeted cleanup requires both worktree path and lifecycle generation"
                )
            if args.mode == "report" and args.target_worktree:
                raise WorktreeLifecycleError("target selectors are only valid for apply mode")
            pr_states = None
            if args.pr_state_file:
                pr_states = json.loads(
                    Path(args.pr_state_file).read_text(encoding="utf-8")
                )
            if args.mode == "apply":
                if pr_states is None:
                    raise WorktreeLifecycleError(
                        "janitor apply requires --pr-state-file"
                    )
                if lease_path is None:
                    raise WorktreeLifecycleError(
                        "janitor apply requires --lease-file"
                    )
                result = janitor_apply(
                    cwd,
                    registry_path=registry_path,
                    pr_states=pr_states,
                    lease_path=lease_path,
                    stale_after_days=args.stale_after_days,
                    target_worktree=(
                        Path(args.target_worktree)
                        if args.target_worktree is not None
                        else None
                    ),
                    target_generation=args.target_generation,
                )
            else:
                active_leases = (
                    _load_active_lease_snapshot(lease_path)
                    if lease_path is not None
                    else None
                )
                result = janitor_report(
                    cwd,
                    registry_path=registry_path,
                    pr_states=pr_states,
                    active_leases=active_leases,
                    stale_after_days=args.stale_after_days,
                )
    except WorktreeLifecycleError as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    _print_json(result)
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
