from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
from typing import Any


@dataclass(frozen=True, slots=True)
class EventProvenance:
    """Instance provenance supplied by an event producer."""

    instance_id: str
    instance_role: str | None
    environment: str | None

    @classmethod
    def from_bundle_getter(
        cls, get_settings_bundle: Callable[[], Any]
    ) -> EventProvenance | None:
        """Resolve provenance at an explicit producer boundary, failing closed."""
        try:
            bundle = get_settings_bundle()
            instance = bundle.instance
        except Exception:
            return None
        return cls.from_instance(instance)

    @classmethod
    def from_instance(cls, instance: Any) -> EventProvenance | None:
        """Adapt a configured instance value without importing its owner module."""
        if instance is None:
            return None
        try:
            instance_id = getattr(instance, "id", None)
            instance_role = getattr(instance, "role", "master")
            environment = getattr(instance, "environment", "prod")
        except Exception:
            return None
        if not isinstance(instance_id, str) or not instance_id:
            return None
        return cls(
            instance_id=instance_id,
            instance_role=(
                instance_role
                if isinstance(instance_role, str) and instance_role in {"master", "satellite"}
                else None
            ),
            environment=(
                environment
                if isinstance(environment, str) and environment in {"dev", "prod", "test"}
                else None
            ),
        )

    def as_metadata(self) -> dict[str, str] | None:
        if self.instance_role is None or self.environment is None:
            return None
        return {
            "instance_id": self.instance_id,
            "instance_role": self.instance_role,
            "environment": self.environment,
        }


__all__ = ["EventProvenance"]
