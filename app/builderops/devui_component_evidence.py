"""Finite DevUI component observation. Independent of system receipt qualification."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

FILENAME = "devui-installed-component.v1"
CONTRACT = "devui_installed_component.v1"
IDENTITY_FIELDS = ("source_sha", "image_digest", "config_fingerprint")
READER_GID = 101


def _unique_fields(pairs: list[tuple[str, str]]) -> dict[str, str]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous component evidence")
    return fields


def _operator_file(info: os.stat_result) -> bool:
    return info.st_uid == 0 and info.st_gid == READER_GID


def read_component_time(directory: Path, *, source_sha: str, image_digest: str,
                        config_fingerprint: str) -> str | None:
    """Read only the fixed operator publication, never private attempts or baselines."""
    path = directory / FILENAME
    try:
        if directory.is_symlink():
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not _operator_file(info) or stat.S_IMODE(info.st_mode) != 0o640
                    or info.st_size > 1024):
                return None
            raw = stream.read(1025)
            if (len(raw) != info.st_size or not os.path.samestat(path.lstat(), info)
                    or os.fstat(fd).st_ctime_ns != info.st_ctime_ns):
                return None
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(value, dict) or set(value) != {"contract", "deployed_at", *IDENTITY_FIELDS}:
            return None
        if not isinstance(value["deployed_at"], str) or not value["deployed_at"].endswith("+00:00"):
            return None
        observed = datetime.fromisoformat(value["deployed_at"])
        if (value["contract"] != CONTRACT or value["source_sha"] != source_sha
                or value["image_digest"] != image_digest or value["config_fingerprint"] != config_fingerprint
                or observed.tzinfo is None or observed > datetime.now(timezone.utc)):
            return None
        return observed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return None
