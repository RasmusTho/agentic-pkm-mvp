"""Production composition for write policy and the health evaluator."""

from collections.abc import Iterable

from app.health_contract import DEFAULT_CONTRACT
from app.health_snapshot import HealthSnapshotProvider
from app.write_guard_policy import (
    DEFAULT_BOOTSTRAP_ACTIONS,
    SOURCE_BACKED_REBUILD_ACTION,
    WriteGuardPolicy,
    WritesBlockedError,
)


class WriteGuard(WriteGuardPolicy):
    def __init__(
        self,
        snapshot_fn: HealthSnapshotProvider | None = None,
        *,
        bootstrap_actions: Iterable[str] = DEFAULT_BOOTSTRAP_ACTIONS,
    ) -> None:
        super().__init__(
            DEFAULT_CONTRACT.evaluate if snapshot_fn is None else snapshot_fn,
            bootstrap_actions=bootstrap_actions,
        )


DEFAULT_WRITE_GUARD = WriteGuard()

__all__ = [
    "WriteGuard",
    "DEFAULT_WRITE_GUARD",
    "DEFAULT_BOOTSTRAP_ACTIONS",
    "SOURCE_BACKED_REBUILD_ACTION",
    "WritesBlockedError",
]
