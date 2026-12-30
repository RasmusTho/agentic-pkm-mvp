State: Controlled BuilderOps Vault API/tool boundary implemented for #1503. Promotion gateway mechanics are documented separately in `docs/builderops/BUILDEROPS_PROMOTION_GATEWAY.md`; generated projection mechanics are documented separately in `docs/builderops/BUILDEROPS_VAULT_PROJECTIONS.md`; this API/tool boundary still does not execute promotion gateway or projection-generation operations. No migrations, rich UI, public remote deployment, or product/runtime authority changes are implemented here.
Doc role: BuilderOps API and tool boundary reference
Authority: Documents the #1503 controlled boundary over the BuilderOps store. Store mechanics remain owned by `docs/builderops/BUILDEROPS_VAULT_STORE.md`; object semantics remain owned by `docs/builderops/BUILDEROPS_VAULT_OBJECT_MODEL.md`; authority boundaries remain owned by ADR-0010.
Owner: BuilderOps governance
Temporal class: operational
Review cadence: event-driven
Source of truth: app/builderops/boundary.py, app/planner/tools.py, docs/settings/tools/mcp.builderops.*.yaml
Last reviewed: 2026-06-01
Last verified against: issue #1503

# BuilderOps Vault Boundary

## Scope

#1503 exposes a controlled local boundary over BuilderOps Vault records for agent use.

The Product-hosted HTTP API (`/api/builderops/*`) was removed in #7097. Local use goes through
`python -m app.builderops builderops ...`; remote use goes through the authenticated control-plane
service (`docs/BUILDEROPS_CONTROL_PLANE/README.md`).

The MCP-style tool boundary exposes these descriptor IDs:

- `mcp.builderops.list_records`
- `mcp.builderops.read_record`
- `mcp.builderops.create_worklog`
- `mcp.builderops.create_learning_signal`
- `mcp.builderops.create_promotion_intent`
- `mcp.builderops.append_receipt`

The tool boundary uses the `BuilderOpsBoundary` facade and delegates persistence/validation to the
BuilderOps store. It preserves actor identity, idempotency keys, source refs, and receipt fields
instead of bypassing the store layer.

## Agent Safety

The following operations are autonomous-agent-safe when source refs and actor identity are truthful:

- health checks
- list/read BuilderOps records
- create `AgentWorklog`
- create `LearningSignal`
- create staged `PromotionIntent`
- append `BuilderOpsReceipt` for a BuilderOps operation the agent performed

The following operations require human/governance review and are not implemented by this API/tool
boundary:

- execute a `PromotionIntent`
- generate or publish repo projection files
- mutate repo authority surfaces
- mutate GitHub authority surfaces
- mutate product/runtime truth
- publish a generated projection as truth

Creating a `PromotionIntent` is not promotion execution. Explicit promotion proposal and receipt
work is handled by the separate promotion gateway, not by autonomous MCP/API calls.

## Tool Execution

No Product entrypoint supplies `BuilderOpsMCPBinding`: `python -m app.cli ask` refuses a Builder tool
call. A Builder consumer must supply the binding explicitly. Real `mcp.builderops.*` execution requires `mcp_builderops_enable` and an
`allowed_mcp_tools` list containing the exact tool ID. If `builderops_db_path` is set in tool
settings, the boundary uses that database. Otherwise normal BuilderOps path resolution applies.

An unavailable binding, disabled tool, or missing or disallowed allowlist entry produces an
`mcp_tool_error` before execution. BuilderOps validation errors retain their typed tool error.
An uncertain Builder outcome is not automatically retried. On checkpoint resume, an uncompleted
Builder mutation requires reconciliation before a new invocation. Read-only operations can resume.
Existing compensation of completed predecessor steps remains governed by the orchestrator.
Product-only orchestration can run without loading the BuilderOps implementation.

## Authority Boundary

This boundary is BuilderOps operational infrastructure. It does not replace GitHub Issues as the
current executable task-contract surface, does not bypass PR review, and does not make BuilderOps
records into repo/product/runtime truth.

Promotion across authority classes remains explicit and is handled by the separate promotion gateway
plus the normal target authority gate.
