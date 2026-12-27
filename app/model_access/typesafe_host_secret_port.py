"""Narrow host operations consumed by the Product and Builder TypeSafe executors."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from app.model_access.typesafe_acceptance_marker import AcceptanceConsumer


class TypeSafeHostSecretOperations(Protocol):
    """Existing host credential and one-use marker operations at the composition seam."""

    def resolve_typesafe_provider_key(self) -> str:
        """Resolve and validate the declared MARR TypeSafe binding."""

    def consume_acceptance_once(
        self, consumer: AcceptanceConsumer, directory: Path | None
    ) -> bool:
        """Exclusively consume the durable allowance owned by one caller."""
