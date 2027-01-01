"""Shared value types and canonical hashing for Builder System contracts.

Canonical bytes identify stored routing receipts and design runs. Changing the
JSON format changes every hash derived from it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Any, ClassVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
)

_UTC_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _validate_utc_timestamp(value: str) -> str:
    if not _UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("timestamp must be second-precision RFC 3339 UTC ending in Z")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError("timestamp must be a real UTC calendar value") from exc
    return value


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _normalize_repository_id(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().casefold()
    return value


RepositoryId = Annotated[
    str,
    BeforeValidator(_normalize_repository_id),
    StringConstraints(
        strip_whitespace=True,
        pattern=r"^[a-z0-9_.-]+/[a-z0-9_.-]+$",
    ),
]


Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


UtcTimestamp = Annotated[str, AfterValidator(_validate_utc_timestamp)]


def canonical_json(value: Any) -> str:
    """Return the only JSON representation used for delivery contract hashes."""

    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        str_min_length=1,
    )


class CanonicalDeliveryContract(_StrictFrozenModel):
    """Base for top-level, hash-addressable delivery contracts."""

    contract_family: ClassVar[str]

    def canonical_json(self) -> str:
        return canonical_json(self)

    def canonical_bytes(self) -> bytes:
        return self.canonical_json().encode("utf-8")

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()
