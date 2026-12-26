"""Fence atomic runtime env writes by publication generation on macOS and Linux."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

# The CLI is also invoked directly from scripts/lib, outside the package path.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.compose_env import (
    compose_env_literal, require_single_line, validate_runtime_inputs,
)


class WriterBusy(Exception):
    """A writer was superseded or the short file lock could not be acquired."""


class DuplicateAssignment(ValueError):
    """A runtime env snapshot contains more than one assignment for a key."""


def _assignment_positions(lines: list[str]) -> dict[str, int]:
    # Match the native reader, including its optional export prefix and spaces.
    positions: dict[str, int] = {}
    for index, line in enumerate(lines):
        match = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line.strip())
        if match:
            key = match.group(1)
            if key in positions:
                raise DuplicateAssignment
            positions[key] = index
    return positions


def _snapshot_lines(path: Path) -> list[str]:
    raw = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    if any(char in raw for char in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        raise ValueError("invalid runtime env separator")
    return raw.removesuffix("\n").split("\n") if raw else []


@contextmanager
def _locked_state(target: Path) -> Iterator[tuple[int, dict[str, object]]]:
    if target.name.casefold().endswith(".writer.lock"):
        raise ValueError("reserved runtime env target")
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("PYTEST_VERSION"):
        root = Path.cwd().resolve()
        if target.resolve() in (root / "tmp/runtime.env", root / "tmp-test/runtime.env"):
            raise ValueError("unscoped test target")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never unlink this inode: every writer must lock the same file.
    lock_path = Path(str(target) + ".writer.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("invalid lock file")
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WriterBusy from None
                time.sleep(0.02)
        metadata = os.fstat(fd)
        named = lock_path.stat(follow_symlinks=False)
        if (metadata.st_dev, metadata.st_ino, metadata.st_nlink) != (
            named.st_dev, named.st_ino, 1
        ):
            raise WriterBusy
        raw = os.read(fd, 4096)
        try:
            state = json.loads(raw) if raw else {}
        except (ValueError, UnicodeError):
            state = {}
        yield fd, state if isinstance(state, dict) else {}
    finally:
        os.close(fd)


def _save_state(fd: int, state: dict[str, object]) -> None:
    data = json.dumps(state).encode()
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    if os.write(fd, data) != len(data):
        raise OSError("incomplete generation")


def _token() -> str:
    token = os.environ.get("PKM_RUNTIME_ENV_WRITER_TOKEN", "")
    if token and not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("invalid generation")
    return token


def _require_owner(state: dict[str, object]) -> None:
    token = _token()
    if not token or state.get("token") != token:
        raise WriterBusy


def publish(target: Path, candidate: Path) -> None:
    if candidate.name.casefold().endswith(".writer.lock"):
        raise ValueError("reserved candidate")
    token = _token()
    with _locked_state(target) as (fd, state):
        if token:
            _require_owner(state)
        _assignment_positions(_snapshot_lines(candidate))
        if not token:
            # Fence active startups before replacing the target. If this fails,
            # the previous file remains intact and the caller sees failure.
            _save_state(fd, {})
        os.replace(candidate, target)


def claim(target: Path) -> None:
    token = _token()
    if not token:
        raise ValueError("missing generation")
    with _locked_state(target) as (fd, _):
        _save_state(fd, {"token": token})


def upsert(target: Path, key: str, value: str) -> None:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValueError("invalid assignment")
    require_single_line(value)
    value = compose_env_literal(value)
    with _locked_state(target) as (_, state):
        _require_owner(state)
        lines = _snapshot_lines(target)
        positions = _assignment_positions(lines)
        needle = key + "="
        if key in positions:
            lines[positions[key]] = needle + value
        else:
            lines.append(needle + value)
        mode = stat.S_IMODE(target.stat().st_mode)
        fd, name = tempfile.mkstemp(dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), mode)
                handle.write("\n".join(lines) + "\n")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def release(target: Path) -> None:
    with _locked_state(target) as (fd, state):
        _require_owner(state)
        _save_state(fd, {})


def main() -> int:
    try:
        if sys.argv[1:] in (["validate-inputs"], ["validate-inputs", "--defer-vault-layout"]):
            try:
                validate_runtime_inputs(os.environ, defer_vault_layout=len(sys.argv) > 2)
            except ValueError as exc:
                print(f"ERROR: runtime env input refused: {exc}", file=sys.stderr)
                return 78
            return 0
        if sys.argv[1:] == ["validate-stdin"]:
            try:
                require_single_line(sys.stdin.read())
            except ValueError:
                print("ERROR: runtime env value refused: multiline value", file=sys.stderr)
                return 78
            return 0
        operation, raw_target, *args = sys.argv[1:]
        target = Path(raw_target)
        if operation == "claim":
            claim(target)
        elif operation == "publish":
            publish(target, Path(args[0]))
        elif operation == "upsert":
            upsert(target, args[0], args[1])
        elif operation == "upsert-stdin":
            data = sys.stdin.buffer.read()
            if not data.endswith(b"\0") or b"\0" in data[:-1]:
                raise ValueError("incomplete runtime env value")
            upsert(target, args[0], data[:-1].decode("utf-8"))
        elif operation == "release":
            release(target)
        else:
            raise ValueError("unknown operation")
    except WriterBusy:
        print("ERROR: runtime env was superseded or is busy; retry startup", file=sys.stderr)
        return 75
    except DuplicateAssignment:
        print("ERROR: runtime env contains duplicate assignments", file=sys.stderr)
        return 1
    except (OSError, ValueError, IndexError, UnicodeError):
        print("ERROR: could not update the selected runtime env", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
