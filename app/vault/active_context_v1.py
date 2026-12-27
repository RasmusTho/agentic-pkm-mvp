"""Public Vault identity for the shared ActiveContextSet V1 contract.

The types are defined once in the passive domain contract. These exports preserve
existing Vault imports and runtime identity for callers of the V1 public surface.
"""

from app.domain.active_context_v1 import (
    ACTIVE_CONTEXT_SET_V1,
    CANONICAL_DEFAULT_SCOPE,
    DEGRADED_REASONS,
    WORKSPACE_STATE_BOUND,
    WORKSPACE_STATE_NONE,
    ActiveContextBinding,
    ActiveContextError,
    ActiveContextSetV1,
    AuthSubject,
    ContextPosture,
    DegradedContextError,
    DimensionFilter,
    PrincipalContext,
    PrincipalKind,
    WorkspaceState,
    selection_capability_digest,
)

__all__ = [
    "ACTIVE_CONTEXT_SET_V1",
    "CANONICAL_DEFAULT_SCOPE",
    "DEGRADED_REASONS",
    "WORKSPACE_STATE_BOUND",
    "WORKSPACE_STATE_NONE",
    "ActiveContextBinding",
    "ActiveContextError",
    "ActiveContextSetV1",
    "AuthSubject",
    "ContextPosture",
    "DegradedContextError",
    "DimensionFilter",
    "PrincipalContext",
    "PrincipalKind",
    "WorkspaceState",
    "selection_capability_digest",
]
