"""Public contract for the platform-owned archive volume authority."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol


class ArchiveVolumeUnavailable(RuntimeError):
    """The platform refused to establish archive volume authority."""


class ArchiveVolumePreEffectRefusal(RuntimeError):
    """The owner proved that archive relocation has not begun."""


class ArchiveVolumeMetadata(Protocol):
    @property
    def archive_id(self) -> str: ...

    @property
    def mountpoint(self) -> Path: ...


class ArchiveVolumeProof(Protocol):
    @property
    def ready(self) -> bool: ...

    @property
    def archive_ref(self) -> str: ...

    @property
    def mountpoint(self) -> Path: ...

    @property
    def archive_generation(self) -> str: ...


ArchiveVolumeVerifier = Callable[[object, str | None, Path], bool]


class ArchiveVolumeAuthority(Protocol):
    """Supplied by composition. Only the provider can authenticate its proofs."""

    def load_channel_archive_metadata(
        self, *, config_root: Path, channel: str
    ) -> ArchiveVolumeMetadata: ...

    def require_archive_volume_ready(
        self, metadata: Any, *, expected_channel: str
    ) -> ArchiveVolumeProof: ...

    def is_verified_archive_volume_ready(
        self, proof: object, expected_archive_ref: str | None, expected_mountpoint: Path
    ) -> bool: ...
