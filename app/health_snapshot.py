"""The health data consumed by write policy, independent of diagnostics."""

from collections.abc import Callable
from typing import Any

HealthSnapshotProvider = Callable[[], dict[str, Any]]

# Shared by the evaluator and write policy. A diagnostic status cannot grant
# write authority; the guard applies this policy to the supplied snapshot.
WRITE_BLOCKED_STATES = {"safe_mode", "unhealthy"}
