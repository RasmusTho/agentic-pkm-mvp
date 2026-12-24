"""Builder tool composition and refusal contracts for issue #6922."""
from __future__ import annotations

import hashlib
import inspect
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
from click.testing import CliRunner

from app.builderops.boundary import BuilderOpsMCPBinding
from app.builderops.store import SqliteBuilderOpsStore
from app.orchestrator.executor import MockPlanExecutor
from app.orchestrator.runtime import Orchestrator
from app.orchestrator.v2_runtime import OrchestratorV2
from app.planner.schema import Plan, PlanMetadata, PlanStep
from app.stores.plan_store import MemoryPlanStore
from scripts.package_registry import PublicInterfaceContract, public_interface_violations

ROOT = Path(__file__).resolve().parents[2]
TOOL = "mcp.builderops.create_worklog"


def _args() -> dict[str, Any]:
    return {
        "summary": "Synthetic worklog",
        "body": "Isolated proof",
        "task_context": {"fixture": True},
        "source_refs": [{"ref_type": "github_issue", "ref": "#6922"}],
        "created_by": {"actor_type": "agent", "id": "test-agent"},
    }


def _plan(path: Path, *, retries: int = 0) -> Plan:
    return Plan(
        id="synthetic-builder-plan",
        meta=PlanMetadata(goal="Synthetic proof", source_object_uuid="synthetic", created_by="test"),
        context={"tool_settings": {
            "mcp_builderops_enable": True,
            "allowed_mcp_tools": [TOOL],
            "builderops_db_path": str(path),
        }},
        steps=[PlanStep(
            id="write", kind="tool_call", description="Create synthetic worklog",
            tool=TOOL, tool_args=_args(), metadata={"retry_count": retries, "retry_backoff_ms": 1},
        )],
    )


def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("POLICY_ENFORCE", "0")
    monkeypatch.delenv("AUDIT_LOG_PATH", raising=False)
    monkeypatch.delenv("MCP_VAULT_ENABLE", raising=False)


def test_builder_tool_binding_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch)
    contract = PublicInterfaceContract("no-builder", "app.builderops", ())
    executor_path = ROOT / "app/orchestrator/executor.py"
    assert public_interface_violations([executor_path], repo_root=ROOT, contracts=(contract,)) == ()

    # A local reverse import is detected by the same graph check.
    fake = tmp_path / "app/orchestrator/executor.py"
    fake.parent.mkdir(parents=True)
    fake.write_text(executor_path.read_text() + "\ndef forbidden():\n    from app.builderops.models import BuilderOpsValidationError\n", encoding="utf-8")
    builder_dir = tmp_path / "app/builderops"
    builder_dir.mkdir(parents=True)
    for name in ("__init__.py", "models.py"):
        (builder_dir / name).write_text("", encoding="utf-8")
    violations = public_interface_violations([fake], repo_root=tmp_path, contracts=(contract,))
    assert [violation.target for violation in violations] == ["app.builderops.models"]

    # Start the Product runtime in a fresh interpreter with all Builder imports forbidden.
    code = """
import sys
class BlockBuilder:
    def find_spec(self, fullname, path, target=None):
        if fullname == "app.builderops" or fullname.startswith("app.builderops."):
            raise ImportError("Builder implementation forbidden: " + fullname)
sys.meta_path.insert(0, BlockBuilder())
from app.orchestrator.runtime import Orchestrator
from app.planner.schema import Plan, PlanMetadata, PlanStep
plan = Plan(id="product", meta=PlanMetadata(goal="test", source_object_uuid="synthetic",
    created_by="test"), steps=[PlanStep(id="search", kind="tool_call",
    description="search", tool="mcp.search.objects", tool_args={"query": "synthetic"})])
assert Orchestrator().run_plan(plan)[0]["status"] == "ok"
assert not any(n == "app.builderops" or n.startswith("app.builderops.") for n in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=os.environ.copy(),
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr

    # Exercise the actual CLI composition, including the real store and orchestration.
    import app.cli as cli_module
    import app.orchestrator.handler as handler_module

    db = tmp_path / "builder.sqlite3"
    plan = _plan(db)
    store = MemoryPlanStore()
    monkeypatch.setattr(handler_module, "plan_for_event", lambda event, ctx: plan)
    monkeypatch.setattr(handler_module, "get_plan_store", lambda: store)
    cli_result = CliRunner().invoke(cli_module.cli, ["ask", "synthetic question"])
    assert cli_result.exit_code == 0, (cli_result.output, cli_result.exception)
    records = SqliteBuilderOpsStore(db).list_records("AgentWorklog")
    assert len(records) == 1
    assert records[0]["created_by"] == _args()["created_by"]
    assert records[0]["source_refs"] == _args()["source_refs"]

    # Swap the implementation while retaining the same consumer and plan.
    class Substitute:
        name = "Substitute"
        enable_setting = "mcp_builderops_enable"
        validation_error = ValueError

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def recognizes(self, tool_name: str) -> bool:
            return tool_name == TOOL

        def execute(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            return {"status": "ok", "record": {"id": "substitute"}}

    consumer_hash = hashlib.sha256(inspect.getsource(Orchestrator.run_plan).encode()).hexdigest()
    substitute = Substitute()
    results = Orchestrator(executor=MockPlanExecutor(mcp_tool_binding=substitute)).run_plan(plan)
    assert results[0]["result"]["result"]["record"]["id"] == "substitute"
    assert substitute.calls == [{
        "tool_name": TOOL, "tool_args": _args(), "settings": plan.context["tool_settings"],
    }]
    assert hashlib.sha256(inspect.getsource(Orchestrator.run_plan).encode()).hexdigest() == consumer_hash
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1


def test_builder_tool_binding_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch)
    db = tmp_path / "builder.sqlite3"
    executor = MockPlanExecutor(mcp_tool_binding=BuilderOpsMCPBinding())
    monkeypatch.setattr(executor, "_run_vault_append", lambda *a, **k: pytest.fail("Product fallthrough"))

    for change in (
        {"mcp_builderops_enable": False},
        {"allowed_mcp_tools": []},
        {"allowed_mcp_tools": None},
        {"allowed_mcp_tools": TOOL + ".extra"},
    ):
        plan = _plan(db)
        plan.context["tool_settings"].update(change)
        result = Orchestrator(executor=executor).run_plan(plan)[0]
        assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
        assert not db.exists()

    result = Orchestrator().run_plan(_plan(db))[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert not db.exists()

    invalid = _plan(db)
    invalid.steps[0].tool_args["source_refs"] = []
    result = Orchestrator(executor=executor).run_plan(invalid)[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert "BuilderOps tool failed" in result["error"]
    assert SqliteBuilderOpsStore(db).list_records() == []

    # Simulate a lost response after a real commit. V2 retry must not repeat it.
    class LostResponse(BuilderOpsMCPBinding):
        calls = 0

        def execute(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            super().execute(**kwargs)
            raise RuntimeError("response lost")

    binding = LostResponse()
    v2 = OrchestratorV2(executor=MockPlanExecutor(mcp_tool_binding=binding))
    result = v2.run_plan(_plan(db, retries=2))[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert "outcome unknown" in result["error"]
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1
