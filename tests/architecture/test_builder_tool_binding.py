"""Builder tool composition and refusal contracts for issue #6922."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event, Lock, Timer
from typing import Any

import pytest
from click.testing import CliRunner

from app.builderops.boundary import BuilderOpsMCPBinding
from app.builderops.store import SqliteBuilderOpsStore
from app.orchestrator.executor import MockPlanExecutor, StepExecutionError
from app.orchestrator.runtime import Orchestrator
from app.orchestrator.v2_runtime import CheckpointStore, OrchestratorV2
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

    # Compose the real Builder binding explicitly; the Product CLI no longer supplies one.
    import app.cli as cli_module
    import app.orchestrator.handler as handler_module

    db = tmp_path / "builder.sqlite3"
    plan = _plan(db)
    Orchestrator(executor=MockPlanExecutor(mcp_tool_binding=BuilderOpsMCPBinding())).run_plan(plan)
    records = SqliteBuilderOpsStore(db).list_records("AgentWorklog")
    assert len(records) == 1
    assert records[0]["created_by"] == _args()["created_by"]
    assert records[0]["source_refs"] == _args()["source_refs"]

    # The same Builder call planned through the Product CLI is refused and writes nothing.
    store = MemoryPlanStore()
    monkeypatch.setattr(handler_module, "plan_for_event", lambda event, ctx: plan)
    monkeypatch.setattr(handler_module, "get_plan_store", lambda: store)
    cli_result = CliRunner().invoke(cli_module.cli, ["ask", "synthetic question"])
    assert "MCP tool binding unavailable" in f"{cli_result.output}{cli_result.exception}"
    assert SqliteBuilderOpsStore(db).list_records("AgentWorklog") == records

    # Swap the implementation while retaining the same consumer and plan.
    class Substitute:
        name = "Substitute"
        enable_setting = "mcp_builderops_enable"
        validation_error = ValueError

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def recognizes(self, tool_name: str) -> bool:
            return tool_name == TOOL

        def is_read_only(self, tool_name: str) -> bool:
            return False

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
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

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            super().execute_tool(**kwargs)
            raise RuntimeError("response lost")

    binding = LostResponse()
    v2 = OrchestratorV2(executor=MockPlanExecutor(mcp_tool_binding=binding))
    result = v2.run_plan(_plan(db, retries=2))[0]
    assert result["status"] == "error" and result["error_type"] == "mcp_tool_error"
    assert "outcome unknown" in result["error"]
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1

    _check_checkpoint_recovery(tmp_path, monkeypatch)
    _check_in_flight_scheduling(tmp_path, monkeypatch)
    _check_delayed_effects(tmp_path, monkeypatch)
    _check_first_effect_checkpoint(tmp_path, monkeypatch)
    _check_overlapping_writes(tmp_path, monkeypatch)


class _SerializedCheckpoints(CheckpointStore):
    """Retain the same serialized checkpoint across independent V2 instances."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def save_checkpoint(self, checkpoint_key: str, checkpoint_data: dict[str, Any]) -> None:
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        data[checkpoint_key] = checkpoint_data
        self.path.write_text(json.dumps(data))

    def load_checkpoint(self, checkpoint_key: str) -> dict[str, Any] | None:
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        return data.get(checkpoint_key)


def _check_checkpoint_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "checkpoint-builder.sqlite3"
    plan = _plan(db, retries=2)
    plan.steps.insert(0, PlanStep(id="prepare", kind="note", description="Prepare"))
    plan.steps[1].depends_on = ["prepare"]
    serialized_plan = plan.model_dump_json()
    checkpoint_path = tmp_path / "checkpoints.json"
    checkpoints = _SerializedCheckpoints(checkpoint_path)

    class LostResponse(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            super().execute_tool(**kwargs)
            raise RuntimeError("response lost after commit")

    class ObservedBinding(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return super().execute_tool(**kwargs)

    lost = LostResponse()
    first = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=lost),
        checkpoint_store=checkpoints, checkpoint_interval=1,
    ).run_plan(Plan.model_validate_json(serialized_plan))
    assert next(r for r in first if r["step_id"] == "write")["error_type"] == "mcp_tool_error"
    assert lost.calls == 1
    snapshot = checkpoints.load_checkpoint("checkpoint-" + plan.id)
    assert snapshot is not None and snapshot["completed_steps"] == ["prepare"]
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1

    observed = ObservedBinding()
    for _ in range(2):
        checkpoints = _SerializedCheckpoints(checkpoint_path)
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=observed),
            checkpoint_store=checkpoints, checkpoint_interval=1,
        ).run_plan(Plan.model_validate_json(serialized_plan))
        failure = next(r for r in result if r["step_id"] == "write")
        assert failure["error_type"] == "mcp_tool_error"
        assert "reconcile before resuming" in failure["error"]
        assert checkpoints.load_checkpoint("checkpoint-" + plan.id) == snapshot
    assert observed.calls == 0
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1

    # Admission and binding/enablement checks still precede the resume refusal.
    denied = Plan.model_validate_json(serialized_plan)
    denied.steps[1].agent_id = "unknown-test-agent"
    monkeypatch.setenv("POLICY_ENFORCE", "1")
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=observed), checkpoint_store=checkpoints,
    ).run_plan(denied)
    assert next(r for r in result if r["step_id"] == "write")["error_type"] == "policy_denied"
    monkeypatch.setenv("POLICY_ENFORCE", "0")
    for executor, settings, expected in (
        (MockPlanExecutor(), {}, "binding unavailable"),
        (MockPlanExecutor(mcp_tool_binding=observed), {"mcp_builderops_enable": False}, "disabled"),
    ):
        denied = Plan.model_validate_json(serialized_plan)
        denied.context["tool_settings"].update(settings)
        result = OrchestratorV2(executor=executor, checkpoint_store=checkpoints).run_plan(denied)
        assert expected in next(r for r in result if r["step_id"] == "write")["error"]
    assert observed.calls == 0

    # Read-only Builder tools and Product tools can execute after a checkpoint.
    for tool in ("mcp.builderops.list_records", "mcp.search.objects"):
        read = Plan.model_validate_json(serialized_plan)
        read.id = "read-" + tool
        read.steps[1].tool = tool
        read.steps[1].tool_args = {} if tool.startswith("mcp.builderops.") else {"query": "synthetic"}
        read.context["tool_settings"]["allowed_mcp_tools"] = [tool]
        checkpoints.save_checkpoint("checkpoint-" + read.id, {
            "completed_steps": ["prepare"], "step_results": {"prepare": {"note": "Prepare"}},
        })
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=observed), checkpoint_store=checkpoints,
        ).run_plan(read)
        assert next(r for r in result if r["step_id"] == "write")["status"] == "ok"
    assert observed.calls == 1

    # An acknowledged mutation is restored from the checkpoint and never invoked again.
    complete = _plan(tmp_path / "acknowledged.sqlite3")
    completed_path = tmp_path / "completed-checkpoints.json"
    counted = ObservedBinding()
    for _ in range(2):
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=counted),
            checkpoint_store=_SerializedCheckpoints(completed_path), checkpoint_interval=1,
        ).run_plan(Plan.model_validate_json(complete.model_dump_json()))
        assert next(r for r in result if r["step_id"] == "write")["status"] == "ok"
    assert counted.calls == 1

    assert len(SqliteBuilderOpsStore(tmp_path / "acknowledged.sqlite3").list_records()) == 1

    # An existing empty checkpoint is still a resume, even after its contents were emptied.
    empty = _SerializedCheckpoints(tmp_path / "empty-checkpoint.json")
    empty.save_checkpoint("checkpoint-" + complete.id, {})
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=counted), checkpoint_store=empty,
    ).run_plan(complete)
    assert next(r for r in result if r["step_id"] == "write")["error_type"] == "mcp_tool_error"
    assert counted.calls == 1


def _check_in_flight_scheduling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.orchestrator.v2_runtime as runtime

    started, release = Event(), Event()

    class BlockingBinding(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            started.set()
            assert release.wait(5), "scheduler did not release the in-flight tool"
            return super().execute_tool(**kwargs)

    class CoordinatedExecutor(MockPlanExecutor):
        def execute_step(self, step: PlanStep, context: Any) -> dict[str, Any]:
            if step.id == "prepare":
                assert started.wait(5), "Builder tool was not scheduled in parallel"
            return super().execute_step(step, context)

    original_as_completed = runtime.as_completed
    scheduling_rounds = 0

    def observe_scheduling(futures: Any) -> Any:
        nonlocal scheduling_rounds
        scheduling_rounds += 1
        if scheduling_rounds == 2:
            release.set()
        return original_as_completed(futures)

    db = tmp_path / "parallel-builder.sqlite3"
    plan = _plan(db)
    plan.steps.append(PlanStep(id="prepare", kind="note", description="Independent"))
    binding = BlockingBinding()
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "as_completed", observe_scheduling)
        results = OrchestratorV2(
            executor=CoordinatedExecutor(mcp_tool_binding=binding),
            max_workers=2, checkpoint_interval=1,
            checkpoint_store=_SerializedCheckpoints(tmp_path / "parallel-checkpoint.json"),
        ).run_plan(plan)
    assert {r["step_id"]: r["status"] for r in results} == {"prepare": "ok", "write": "ok"}
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1


def _check_delayed_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.orchestrator.v2_runtime as runtime

    # A timeout can be observed while the owner is still working. The owner
    # eventually commits, and neither retry nor checkpoint resume may repeat it.
    db = tmp_path / "timeout-builder.sqlite3"
    plan = _plan(db, retries=2)
    plan.context["tool_settings"]["tool_timeout_seconds"] = 0.05
    plan.steps.insert(0, PlanStep(id="prepare", kind="note", description="Prepare"))
    plan.steps[1].depends_on = ["prepare"]
    serialized = plan.model_dump_json()
    checkpoint_path = tmp_path / "timeout-checkpoints.json"
    release = Event()

    class DelayedBinding(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            timer = Timer(0.2, release.set)
            timer.start()
            try:
                assert release.wait(5)
                return super().execute_tool(**kwargs)
            finally:
                timer.cancel()

    binding = DelayedBinding()
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=binding),
        checkpoint_store=_SerializedCheckpoints(checkpoint_path), checkpoint_interval=1,
    ).run_plan(Plan.model_validate_json(serialized))
    assert next(r for r in result if r["step_id"] == "write")["error_type"] == "tool_timeout"
    assert binding.calls == 1
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=binding),
        checkpoint_store=_SerializedCheckpoints(checkpoint_path),
    ).run_plan(Plan.model_validate_json(serialized))
    assert next(r for r in result if r["step_id"] == "write")["error_type"] == "mcp_tool_error"
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1

    # A failed sibling cannot cancel an already-running effect. V2 waits for
    # it, and resuming from the predecessor checkpoint refuses the write.
    started, release_failure = Event(), Event()
    db = tmp_path / "cancelled-builder.sqlite3"
    plan = _plan(db)
    plan.steps.insert(0, PlanStep(id="prepare", kind="note", description="Prepare"))
    plan.steps[1].depends_on = ["prepare"]
    plan.steps.append(PlanStep(id="fail", kind="note", description="Fail", depends_on=["prepare"]))
    serialized = plan.model_dump_json()
    checkpoint_path = tmp_path / "cancelled-checkpoints.json"

    class InFlightBinding(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            started.set()
            assert release_failure.wait(5)
            return super().execute_tool(**kwargs)

    class FailingExecutor(MockPlanExecutor):
        def execute_step(self, step: PlanStep, context: Any) -> dict[str, Any]:
            if step.id == "fail":
                assert started.wait(5)
                raise StepExecutionError("synthetic sibling failure", error_type="fixture", retryable=False)
            return super().execute_step(step, context)

    original_error = runtime.emit_step_error

    def observe_failure(**kwargs: Any) -> None:
        original_error(**kwargs)
        if kwargs["step"].id == "fail":
            release_failure.set()

    binding = InFlightBinding()
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "emit_step_error", observe_failure)
        result = OrchestratorV2(
            executor=FailingExecutor(mcp_tool_binding=binding), max_workers=2,
            checkpoint_store=_SerializedCheckpoints(checkpoint_path), checkpoint_interval=1,
        ).run_plan(Plan.model_validate_json(serialized))
    assert next(r for r in result if r["step_id"] == "fail")["error_type"] == "fixture"
    assert binding.calls == 1
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=binding),
        checkpoint_store=_SerializedCheckpoints(checkpoint_path),
    ).run_plan(Plan.model_validate_json(serialized))
    assert next(r for r in result if r["step_id"] == "write")["error_type"] == "mcp_tool_error"
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1


def _check_first_effect_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "first-builder.sqlite3"
    checkpoint_path = tmp_path / "first-checkpoint.json"
    serialized = _plan(db, retries=2).model_dump_json()

    class LostResponse(BuilderOpsMCPBinding):
        calls = 0

        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            super().execute_tool(**kwargs)
            raise RuntimeError("response lost after first commit")

    binding = LostResponse()
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=binding),
        checkpoint_store=_SerializedCheckpoints(checkpoint_path), checkpoint_interval=3,
    ).run_plan(Plan.model_validate_json(serialized))
    assert result[0]["error_type"] == "mcp_tool_error"
    assert binding.calls == 1
    snapshot = _SerializedCheckpoints(checkpoint_path).load_checkpoint("checkpoint-synthetic-builder-plan")
    assert snapshot is not None and snapshot["completed_steps"] == []
    for _ in range(2):
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=binding),
            checkpoint_store=_SerializedCheckpoints(checkpoint_path),
        ).run_plan(Plan.model_validate_json(serialized))
        assert result[0]["error_type"] == "mcp_tool_error"
        assert "reconcile before resuming" in result[0]["error"]
    assert binding.calls == 1
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 1

    class BadCheckpoint(CheckpointStore):
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.saved: dict[str, Any] | None = None
            self.save_attempts = 0

        def save_checkpoint(self, key: str, data: dict[str, Any]) -> None:
            self.save_attempts += 1
            if self.mode == "save_error":
                raise OSError("checkpoint unavailable")
            self.saved = json.loads(json.dumps(data))

        def load_checkpoint(self, key: str) -> dict[str, Any] | None:
            if self.saved is None:
                return None
            if self.mode == "read_error":
                raise OSError("checkpoint unreadable")
            if self.mode == "missing":
                return None
            if self.mode == "empty":
                return {}
            if self.mode == "invalid":
                return {"plan_id": "foreign"}
            if self.mode == "stale":
                return {**self.saved, "timestamp": 0}
            return self.saved

    for mode in ("save_error", "read_error", "missing", "empty", "invalid", "stale"):
        target = tmp_path / (mode + ".sqlite3")
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=binding),
            checkpoint_store=BadCheckpoint(mode),
        ).run_plan(_plan(target))
        assert result[0]["error_type"] == "checkpoint_error"
        assert not target.exists()
    assert binding.calls == 1

    # Caller and binding refusals take precedence over a broken checkpoint.
    for mode in ("missing_binding", "disabled", "disallowed", "invalid_args", "policy"):
        target = tmp_path / ("denied-" + mode + ".sqlite3")
        denied = _plan(target)
        executor = MockPlanExecutor(mcp_tool_binding=binding)
        expected = "mcp_tool_error"
        if mode == "missing_binding":
            executor = MockPlanExecutor()
        elif mode == "disabled":
            denied.context["tool_settings"]["mcp_builderops_enable"] = False
        elif mode == "disallowed":
            denied.context["tool_settings"]["allowed_mcp_tools"] = []
        elif mode == "invalid_args":
            denied.steps[0].tool_args["summary"] = 123
            expected = "invalid_tool_args"
        else:
            denied.steps[0].agent_id = "unknown-test-agent"
            expected = "policy_denied"
        store = BadCheckpoint("save_error")
        with monkeypatch.context() as patch:
            if mode == "policy":
                patch.setenv("POLICY_ENFORCE", "1")
            result = OrchestratorV2(executor=executor, checkpoint_store=store).run_plan(denied)
        assert result[0]["error_type"] == expected
        assert store.save_attempts == 0
        assert not target.exists()
    assert binding.calls == 1

    # Read-only Builder and Product calls need no pre-effect checkpoint.
    for tool, args in (
        ("mcp.builderops.list_records", {}),
        ("mcp.search.objects", {"query": "synthetic"}),
    ):
        plan = _plan(db)
        plan.steps[0].tool = tool
        plan.steps[0].tool_args = args
        plan.context["tool_settings"]["allowed_mcp_tools"] = [tool]
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=BuilderOpsMCPBinding()),
            checkpoint_store=BadCheckpoint("save_error"), checkpoint_interval=99,
        ).run_plan(plan)
        assert result[0]["status"] == "ok"


def _check_overlapping_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.orchestrator.v2_runtime as runtime

    db = tmp_path / "overlap-builder.sqlite3"
    checkpoint_path = tmp_path / "overlap-checkpoint.json"
    plan = _plan(db)
    plan.steps[0].id = "write-a"
    plan.steps[0].tool_args["summary"] = "A"
    second = plan.steps[0].model_copy(deep=True)
    second.id = "write-b"
    second.tool_args["summary"] = "B"
    plan.steps.append(second)
    serialized = plan.model_dump_json()
    both_started, release = Barrier(2), Event()
    calls: list[str] = []
    calls_lock = Lock()

    class OverlappingBinding(BuilderOpsMCPBinding):
        def execute_tool(self, **kwargs: Any) -> dict[str, Any]:
            summary = kwargs["tool_args"]["summary"]
            with calls_lock:
                calls.append(summary)
            snapshot = _SerializedCheckpoints(checkpoint_path).load_checkpoint("checkpoint-" + plan.id)
            assert snapshot is not None and snapshot["completed_steps"] == []
            both_started.wait(timeout=5)
            if summary == "A":
                super().execute_tool(**kwargs)
                raise RuntimeError("lost response")
            assert release.wait(5)
            return super().execute_tool(**kwargs)

    original_error = runtime.emit_step_error

    def observe_failure(**kwargs: Any) -> None:
        original_error(**kwargs)
        if kwargs["step"].id == "write-a":
            release.set()

    binding = OverlappingBinding()
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "emit_step_error", observe_failure)
        result = OrchestratorV2(
            executor=MockPlanExecutor(mcp_tool_binding=binding), max_workers=2,
            checkpoint_store=_SerializedCheckpoints(checkpoint_path), checkpoint_interval=3,
        ).run_plan(Plan.model_validate_json(serialized))
    assert next(r for r in result if r["step_id"] == "write-a")["error_type"] == "mcp_tool_error"
    assert sorted(calls) == ["A", "B"]
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 2
    result = OrchestratorV2(
        executor=MockPlanExecutor(mcp_tool_binding=binding), max_workers=2,
        checkpoint_store=_SerializedCheckpoints(checkpoint_path),
    ).run_plan(Plan.model_validate_json(serialized))
    assert any(r.get("error_type") == "mcp_tool_error" for r in result)
    assert sorted(calls) == ["A", "B"]
    assert len(SqliteBuilderOpsStore(db).list_records("AgentWorklog")) == 2
