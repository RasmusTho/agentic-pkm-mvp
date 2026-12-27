"""Back-compat re-export of the BuilderOps CLI command group.

The command implementation lives in :mod:`app.builderops.cli` so that the
standalone automation entry point (``python3 -m app.builderops``) can load it
WITHOUT importing the broad ``app.cli`` package (whose ``__init__`` pulls in
``httpx``/``watchfiles`` and other runtime-only deps). This module keeps the
historical ``app.cli.builderops`` import path working for the full CLI
(``python3 -m app.cli builderops ...``), which already requires those deps.
"""
from __future__ import annotations

from app.builderops.boundary import BuilderOpsMCPBinding
from app.builderops.cli import builderops
from app.orchestrator.executor import AgentHandler, MockPlanExecutor


def builderops_plan_executor(
    handlers: dict[str, AgentHandler] | None = None,
) -> MockPlanExecutor:
    """Compose the CLI's plan executor with the BuilderOps tool owner."""
    return MockPlanExecutor(handlers=handlers, mcp_tool_binding=BuilderOpsMCPBinding())


__all__ = ["builderops", "builderops_plan_executor"]
