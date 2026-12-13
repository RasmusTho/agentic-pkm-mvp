"""Regressions for the candidate-write descriptor ownership oracle (#6607)."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import gc
import os
from pathlib import Path
import threading

import pytest

from tests.knowledge.candidate_create_oracles import (
    DuplicateClose,
    FdOracle,
    UnknownClose,
    assert_exact_fd_ownership,
)

_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_LIBC = ctypes.CDLL(None, use_errno=True)
_LIBC.open.argtypes = [ctypes.c_char_p, ctypes.c_int]
_LIBC.open.restype = ctypes.c_int
_LIBC.close.argtypes = [ctypes.c_int]
_LIBC.close.restype = ctypes.c_int
_LIBC.dup2.argtypes = [ctypes.c_int, ctypes.c_int]
_LIBC.dup2.restype = ctypes.c_int


def _native_open(path: Path) -> int:
    """Open through libc so the oracle's ``os.open`` wrapper never sees it."""

    fd = _LIBC.open(os.fsencode(path), _DIRECTORY_FLAGS)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "native open failed")
    return fd


def _directory(tmp_path: Path) -> Path:
    directory = tmp_path / "vault"
    directory.mkdir()
    return directory


def test_native_reuse_does_not_misclassify_owned_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    directory = _directory(tmp_path)
    oracle = FdOracle()
    oracle.install(monkeypatch)

    gc.disable()  # keep finalizers from freeing a lower number mid-sequence
    try:
        with oracle.observe():
            owned = os.open(directory, _DIRECTORY_FLAGS)
            ((raw, first),) = oracle.relocations
            assert owned == first[0]
            assert owned in oracle.reserved
            assert raw not in oracle.reserved
            os.close(owned)
            # The kernel hands the owned generation's raw number to a native open,
            # which production code then closes through os.close: two distinct
            # descriptors, each closed exactly once.
            native = _native_open(directory)
            assert native == raw
            os.close(native)
            # A native descriptor opened and closed while a later tracked
            # generation is live is not attributed to that generation either.
            second_owned = os.open(directory, _DIRECTORY_FLAGS)
            native_again = _native_open(directory)
            assert native_again not in oracle.reserved
            os.close(native_again)
            os.close(second_owned)
    finally:
        gc.enable()

    second = oracle.opened[1]
    assert second[0] == second_owned != owned
    assert oracle.close_attempts == [first, second]
    assert oracle.active == {}
    assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)


def test_foreign_descriptor_on_a_reserved_number_is_an_explicit_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    directory = _directory(tmp_path)
    oracle = FdOracle()
    oracle.install(monkeypatch)

    with oracle.observe():
        owned = os.open(directory, _DIRECTORY_FLAGS)
        os.close(owned)
        # Force a native descriptor onto the closed generation's own number. The
        # number is inside the range the oracle verified free, so no unrelated
        # descriptor is touched.
        native = _native_open(directory)
        assert _LIBC.dup2(native, owned) == owned
        assert _LIBC.close(native) == 0
        os.close(owned)

    (token,) = oracle.opened
    assert oracle.close_attempts == [token, UnknownClose(owned, token)]
    with pytest.raises(AssertionError, match="unknown provenance"):
        assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)


def test_owned_duplicate_close_and_duplication_still_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    directory = _directory(tmp_path)

    # A repeated close of an owned generation is proven, even after observe().
    with monkeypatch.context() as patch:
        oracle = FdOracle()
        oracle.install(patch)
        with oracle.observe():
            owned = os.open(directory, _DIRECTORY_FLAGS)
            os.close(owned)
        with pytest.raises(OSError) as closed_twice:
            os.close(owned)
        assert closed_twice.value.errno == errno.EBADF
        (token,) = oracle.opened
        assert oracle.close_attempts == [token, DuplicateClose(token)]
        with pytest.raises(AssertionError, match="closed twice"):
            assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)

    # A stale close is never credited to a concurrent later generation.
    with monkeypatch.context() as patch:
        oracle = FdOracle()
        oracle.install(patch)
        step = threading.Barrier(2, timeout=5)
        stale_errors: list[int] = []
        later: dict[str, int] = {}

        def stale_closer() -> None:
            fd = os.open(directory, _DIRECTORY_FLAGS)
            step.wait()  # both first generations live
            os.close(fd)
            step.wait()  # the other thread opens a later generation
            step.wait()
            try:
                os.close(fd)
            except OSError as exc:
                stale_errors.append(exc.errno)
            step.wait()  # stale close done while the later generation is live

        def reopener() -> None:
            fd = os.open(directory, _DIRECTORY_FLAGS)
            step.wait()
            step.wait()
            later["fd"] = os.open(directory, _DIRECTORY_FLAGS)
            step.wait()
            step.wait()
            os.close(later["fd"])
            os.close(fd)

        with oracle.observe():
            threads = [threading.Thread(target=stale_closer), threading.Thread(target=reopener)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                assert not thread.is_alive()

        assert stale_errors == [errno.EBADF]
        stale_generations = [
            attempt.token
            for attempt in oracle.close_attempts
            if isinstance(attempt, DuplicateClose)
        ]
        assert len(stale_generations) == 1
        (stale_token,) = stale_generations
        later_token = next(token for token in oracle.opened if token[0] == later["fd"])
        assert later_token[1] == 3
        assert oracle.close_attempts.count(later_token) == 1
        assert oracle.close_attempts.count(stale_token) == 1
        assert len(oracle.opened) == 3
        with pytest.raises(AssertionError, match="closed twice"):
            assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)

    # Duplicating an owned descriptor, or dup2-ing over one, is detected.
    for duplicate in ("dup", "dup2_over_owned", "fcntl_dupfd"):
        with monkeypatch.context() as patch:
            oracle = FdOracle()
            oracle.install(patch)
            with oracle.observe():
                owned = os.open(directory, _DIRECTORY_FLAGS)
                if duplicate == "dup":
                    os.close(os.dup(owned))
                elif duplicate == "fcntl_dupfd":
                    os.close(fcntl.fcntl(owned, fcntl.F_DUPFD_CLOEXEC, 0))
                else:
                    other = os.open(os.devnull, os.O_RDONLY)
                    os.dup2(other, owned)
                    os.close(other)
                os.close(owned)
            assert len(oracle.duplicates) == 1
            with pytest.raises(AssertionError, match="duplication detected"):
                assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)

    # Without a close for every generation the assertion cannot pass.
    with monkeypatch.context() as patch:
        oracle = FdOracle()
        oracle.install(patch)
        with oracle.observe():
            kept = os.open(directory, _DIRECTORY_FLAGS)
            closed = os.open(directory, _DIRECTORY_FLAGS)
            os.close(closed)
        try:
            with pytest.raises(AssertionError, match="close count mismatch"):
                assert_exact_fd_ownership(oracle.opened, oracle.close_attempts, oracle.duplicates)
            with pytest.raises(AssertionError):
                assert_exact_fd_ownership(oracle.opened, [], [])
        finally:
            os.close(kept)
