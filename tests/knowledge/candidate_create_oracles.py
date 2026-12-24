from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import os
import re
import resource
import threading

import pytest

FdToken = tuple[int, int, str, str]
DuplicationEvent = tuple[str, int, int]
_STAGE_NAME_RE = re.compile(r"^\.candidate-stage-[0-9a-f]{32}$")
_RESERVED_BASE_CAP = 4096
_RESERVED_SPAN_CAP = 512


@dataclass(frozen=True)
class DuplicateClose:
    """A reserved descriptor number closed again after its generation was closed."""

    token: FdToken


@dataclass(frozen=True)
class UnknownClose:
    """A reserved number closed while it holds a descriptor the oracle did not issue."""

    fd: int
    last_token: FdToken | None


CloseAttempt = FdToken | DuplicateClose | UnknownClose


def _reserved_range() -> range:
    soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft < 0:
        soft = 2 * _RESERVED_BASE_CAP
    base = min(soft // 2, _RESERVED_BASE_CAP)
    return range(base, base + min(soft - base, _RESERVED_SPAN_CAP))


def _fd_is_open(fd: int, fcntl_call: Callable[..., int]) -> bool:
    try:
        fcntl_call(fd, fcntl.F_GETFD)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            return False
        raise
    return True


class FdOracle:
    """Track logical FD generations across success, faults, and real races.

    Each owned open is moved to its own number in a reserved high range before
    production code sees it. The kernel always allocates the lowest free number,
    so native or unrelated descriptors stay below the range and can never take a
    tracked generation's number, and no reserved number is ever issued twice.
    A close is therefore attributed by number without ambiguity: below the range
    it is not owned; inside it, it is the live generation, a proven duplicate
    close of a closed generation, or an explicit unknown.
    """

    def __init__(self) -> None:
        self.opened: list[FdToken] = []
        self.close_attempts: list[CloseAttempt] = []
        self.duplicates: list[DuplicationEvent] = []
        self.active: dict[int, FdToken] = {}
        self.relocations: list[tuple[int, FdToken]] = []
        self.events: list[tuple[object, ...]] = []
        self.reserved = _reserved_range()
        self._generation = 0
        self._retired: dict[int, FdToken] = {}
        self._scope_depth = 0
        self._lock = threading.Lock()

    @contextmanager
    def observe(self) -> Iterator[None]:
        """Limit ownership accounting to the production call under test."""

        with self._lock:
            self._scope_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._scope_depth -= 1
                assert self._scope_depth >= 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_open = os.open
        real_close = os.close
        real_dup = os.dup
        real_dup2 = os.dup2
        real_dup3 = getattr(os, "dup3", None)
        real_fcntl = fcntl.fcntl
        occupied = [fd for fd in self.reserved if _fd_is_open(fd, real_fcntl)]
        assert not occupied, f"reserved descriptor range is in use: {occupied!r}"

        def relocate(raw_fd: int, kind: str, raw_path: str, flags: int, dir_fd: int | None) -> int:
            # Called with the lock held; the raw number never reaches the caller.
            self._generation += 1
            target = self.reserved.start + self._generation
            try:
                assert target in self.reserved, "reserved descriptor range exhausted"
                fd = real_fcntl(raw_fd, fcntl.F_DUPFD_CLOEXEC, target)
            finally:
                real_close(raw_fd)
            if fd != target:
                real_close(fd)
                raise AssertionError(f"reserved descriptor {target} was taken; got {fd}")
            token = (fd, self._generation, kind, raw_path)
            self.active[fd] = token
            self.opened.append(token)
            self.relocations.append((raw_fd, token))
            self.events.append(("open", raw_path, flags, dir_fd, token))
            return fd

        def register_duplicate(operation: str, source_fd: int, duplicate_fd: int) -> int:
            # Called with the lock held across the underlying duplication.
            if operation != "dup" and source_fd == duplicate_fd:
                return duplicate_fd  # dup2(fd, fd) leaves ownership unchanged.
            source = self.active.get(source_fd)
            replaced = self.active.pop(duplicate_fd, None)
            if source is None and replaced is None and duplicate_fd not in self.reserved:
                return duplicate_fd
            if replaced is not None:
                self._retired[duplicate_fd] = replaced
            self.duplicates.append((operation, source_fd, duplicate_fd))
            self.events.append((operation, source_fd, duplicate_fd, source, replaced))
            if source is not None:
                self._generation += 1
                token = (
                    duplicate_fd,
                    self._generation,
                    f"duplicated_{source[2]}",
                    f"{operation}:{source[3]}",
                )
                self.active[duplicate_fd] = token
                self.opened.append(token)
            return duplicate_fd

        def traced_open(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            raw_path = os.fsdecode(path)
            kind = (
                "stage"
                if raw_path.startswith(".candidate-stage-")
                else "directory"
                if flags & getattr(os, "O_DIRECTORY", 0)
                else "file"
            )
            with self._lock:
                if self._scope_depth == 0 or kind == "file":
                    return fd
                return relocate(fd, kind, raw_path, flags, dir_fd)

        def traced_close(fd: int) -> None:
            with self._lock:
                token = self.active.pop(fd, None)
                if token is not None:
                    self.close_attempts.append(token)
                    self.events.append(("close", fd, token))
                    self._retired[fd] = token
                elif fd in self.reserved:
                    last = self._retired.get(fd)
                    attempt: CloseAttempt = (
                        DuplicateClose(last)
                        if last is not None and not _fd_is_open(fd, real_fcntl)
                        else UnknownClose(fd, last)
                    )
                    self.close_attempts.append(attempt)
                    self.events.append(("close", fd, attempt))
                real_close(fd)

        def traced_dup(fd: int) -> int:
            with self._lock:
                return register_duplicate("dup", fd, real_dup(fd))

        def traced_dup2(fd: int, fd2: int, inheritable: bool = True) -> int:
            with self._lock:
                return register_duplicate("dup2", fd, real_dup2(fd, fd2, inheritable=inheritable))

        def traced_fcntl(fd: int, cmd: int, arg: int | bytes = 0, /) -> int | bytes:
            if cmd not in (fcntl.F_DUPFD, fcntl.F_DUPFD_CLOEXEC):
                return real_fcntl(fd, cmd, arg)
            source_fd = fd if isinstance(fd, int) else fd.fileno()
            with self._lock:
                return register_duplicate("fcntl_dupfd", source_fd, real_fcntl(fd, cmd, arg))

        monkeypatch.setattr(os, "open", traced_open)
        monkeypatch.setattr(os, "close", traced_close)
        monkeypatch.setattr(os, "dup", traced_dup)
        monkeypatch.setattr(os, "dup2", traced_dup2)
        monkeypatch.setattr(fcntl, "fcntl", traced_fcntl)
        if real_dup3 is not None:

            def traced_dup3(fd: int, fd2: int, flags: int = 0) -> int:
                with self._lock:
                    return register_duplicate("dup3", fd, real_dup3(fd, fd2, flags))

            monkeypatch.setattr(os, "dup3", traced_dup3)


def assert_exact_fd_ownership(
    opened: list[FdToken],
    close_attempts: list[CloseAttempt],
    duplicates: list[DuplicationEvent],
) -> None:
    assert duplicates == [], f"descriptor duplication detected: {duplicates!r}"
    repeated = [attempt for attempt in close_attempts if isinstance(attempt, DuplicateClose)]
    assert not repeated, f"owned descriptor closed twice: {repeated!r}"
    unknown = [attempt for attempt in close_attempts if not isinstance(attempt, tuple)]
    assert not unknown, f"reserved descriptor closed with unknown provenance: {unknown!r}"
    assert len(close_attempts) == len(
        opened
    ), f"descriptor close count mismatch: opened={opened!r}, closes={close_attempts!r}"
    assert sorted(close_attempts) == sorted(opened), (  # type: ignore[type-var]
        f"descriptor generations mismatch: opened={opened!r}, closes={close_attempts!r}"
    )


def assert_exact_stage_names(names: list[str]) -> None:
    assert names
    assert len(names) == len(set(names))
    for name in names:
        assert _STAGE_NAME_RE.fullmatch(name)
        assert len(name.encode("utf-8")) == 49
        assert not name.endswith(".md")


def assert_cleanup_fence(events: list[tuple[object, ...]]) -> None:
    unlink_indexes = [index for index, event in enumerate(events) if event[0] == "unlink"]
    assert unlink_indexes
    for unlink_index in unlink_indexes:
        assert unlink_index + 1 < len(events)
        assert events[unlink_index + 1][0] == "fsync"


def assert_hidden_stage_state(
    names: list[str],
    *,
    sentinel_name: str,
    expected_owned_count: int,
) -> None:
    assert names.count(sentinel_name) == 1
    owned_names = [name for name in names if name != sentinel_name]
    assert len(owned_names) == expected_owned_count
    if owned_names:
        assert_exact_stage_names(owned_names)


def assert_stage_publication_order(events: list[tuple[object, ...]]) -> None:
    stage_opens = [
        (index, event)
        for index, event in enumerate(events)
        if event[0] == "open" and isinstance(event[4], tuple) and event[4][2] == "stage"
    ]
    assert len(stage_opens) == 1
    open_index, open_event = stage_opens[0]
    stage_token = open_event[4]
    assert isinstance(stage_token, tuple)
    stage_fd = stage_token[0]
    close_indexes = [
        index
        for index, event in enumerate(events)
        if event[0] == "close" and event[2] == stage_token
    ]
    publish_indexes = [index for index, event in enumerate(events) if event[0] == "publish"]
    assert len(close_indexes) == len(publish_indexes) == 1
    fsync_indexes = [
        index
        for index, event in enumerate(events)
        if event[0] == "fsync" and event[1] == stage_fd and open_index < index < close_indexes[0]
    ]
    assert len(fsync_indexes) == 1
    assert open_index < fsync_indexes[0] < close_indexes[0] < publish_indexes[0]
