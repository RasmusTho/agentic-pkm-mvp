"""Write enforcement for a supplied health snapshot provider."""

from collections.abc import Iterable

from app.health_snapshot import HealthSnapshotProvider, WRITE_BLOCKED_STATES

SOURCE_BACKED_REBUILD_ACTION = "product.source_backed_rebuild"

# Provisioning must work before a new vault has a health snapshot. Only these
# exact actions may bypass evaluation, and only when configured on the guard.
DEFAULT_BOOTSTRAP_ACTIONS: frozenset[str] = frozenset(
    {"yggdrasil.scaffold", "vault.layout_ensure", SOURCE_BACKED_REBUILD_ACTION}
)


class WritesBlockedError(RuntimeError):
    def __init__(self, state: str, reason: str | None, action: str) -> None:
        self.state = state
        self.reason = reason
        self.action = action
        reason_text = f": {reason}" if reason else ""
        super().__init__(f"Writes blocked for '{action}' while in '{state}' state{reason_text}")


class WriteGuardPolicy:
    def __init__(
        self,
        snapshot_fn: HealthSnapshotProvider,
        *,
        bootstrap_actions: Iterable[str] = DEFAULT_BOOTSTRAP_ACTIONS,
    ) -> None:
        self.snapshot_fn = snapshot_fn
        self.bootstrap_actions = frozenset(bootstrap_actions) & DEFAULT_BOOTSTRAP_ACTIONS

    def assert_writes_allowed(self, action: str) -> None:
        # Check the exact allowlist before evaluation: a fresh vault may not
        # yet have the layout required to evaluate health.
        if action in self.bootstrap_actions:
            return
        snapshot = self.snapshot_fn()
        state = snapshot.get("state") or ""
        if state in WRITE_BLOCKED_STATES:
            raise WritesBlockedError(state, snapshot.get("reason"), action)
