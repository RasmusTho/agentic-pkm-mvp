"""Plan persistence accepts independent representations and keeps conversion pure."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field

from app.domain.plan import Plan as DomainPlan, PlanStep as DomainStep
from app.objects import DomainObject
from app.orchestrator.runtime import Orchestrator
from app.planner.schema import Plan, PlanMetadata, PlanStep, PlanTrigger
from app.stores.plan_store import MemoryPlanStore

ROOT = Path(__file__).resolve().parents[2]


# An independent representation, including its own nested types. Its serialized
# shape is the same public plan contract consumed by the orchestrator.
class OtherMetadata(BaseModel):
    goal: str
    source_object_uuid: str
    created_by: str
    trace_id: str | None = None


class OtherTrigger(BaseModel):
    event_type: str
    event_id: str
    trace_id: str | None = None


class OtherStep(BaseModel):
    id: str
    kind: str
    description: str
    agent: str | None = None
    agent_id: str | None = None
    intent: str | None = None
    reason: str | None = None
    explanation: str | None = None
    tool: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    step_class: str | None = None
    verify: str | None = None
    budget: float | None = None


class OtherPlan(BaseModel):
    id: str
    meta: OtherMetadata
    steps: list[OtherStep] = Field(default_factory=list)
    trigger: OtherTrigger | None = None
    goal: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    budget: float | None = None


def _consume(store: MemoryPlanStore[Any]) -> list[dict[str, Any]]:
    # The same production consumer runs both representations, with no adapter.
    plan = store.get("plan-1")
    assert plan is not None
    return Orchestrator().run_plan(plan)


def _assert_import_boundary() -> None:
    targets = {
        "app.domain.plan": "app.objects",
        "app.stores.plan_store": "app.planner.schema",
    }
    for module, forbidden in targets.items():
        path = ROOT / (module.replace(".", "/") + ".py")
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != forbidden for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module != forbidden
                assert not (
                    node.module == forbidden.rsplit(".", 1)[0]
                    and any(alias.name == forbidden.rsplit(".", 1)[1] for alias in node.names)
                )
        # Exercise the actual import in a fresh interpreter, then inject the
        # prohibited reverse edge into that module and prove the guard bites.
        script = """
import importlib, importlib.abc, importlib.util, pathlib, sys
module, forbidden, inject = sys.argv[1:]
class Guard(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == forbidden:
            raise ModuleNotFoundError("blocked " + fullname, name=fullname)
        if inject == "yes" and fullname == module:
            file = pathlib.Path(fullname.replace(".", "/") + ".py")
            return importlib.util.spec_from_file_location(fullname, file, loader=self)
    def create_module(self, spec):
        return None
    def exec_module(self, mod):
        source = pathlib.Path(mod.__file__).read_text()
        exec(compile(source + "\\nimport " + forbidden + "\\n", mod.__file__, "exec"), mod.__dict__)
sys.meta_path.insert(0, Guard())
try:
    importlib.import_module(module)
except ModuleNotFoundError as exc:
    if inject != "yes" or exc.name != forbidden:
        raise
else:
    if inject == "yes":
        raise AssertionError("injected dependency escaped the guard")
"""
        for inject in ("no", "yes"):
            result = subprocess.run(
                [sys.executable, "-c", script, module, forbidden, inject],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, result.stdout + result.stderr


def test_plan_persistence_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_import_boundary()
    # Synthetic note steps have no tool effects; suppress the event sinks.
    monkeypatch.setattr("app.orchestrator.runtime.emit_step_started", lambda **kw: None)
    monkeypatch.setattr("app.orchestrator.runtime.emit_step_finished", lambda **kw: None)
    monkeypatch.setattr("app.orchestrator.runtime.emit_step_error", lambda **kw: None)

    meta = dict(goal="g", source_object_uuid="object-1", created_by="synthetic", trace_id="trace-1")
    trigger = dict(event_type="test", event_id="event-1", trace_id="trace-1")
    step = dict(id="step-1", kind="note", description="safe")
    plans = (
        Plan(
            id="plan-1",
            meta=PlanMetadata(**meta),
            trigger=PlanTrigger(**trigger),
            steps=[PlanStep(**step)],
        ),
        OtherPlan(
            id="plan-1",
            meta=OtherMetadata(**meta),
            trigger=OtherTrigger(**trigger),
            steps=[OtherStep(**step)],
        ),
    )
    assert type(plans[0]) is not type(plans[1])
    for plan in plans:
        store = MemoryPlanStore[Any]()
        store.save(plan)
        assert store.get("plan-1") is plan
        assert store.list_by_event("event-1") == [plan]
        assert store.list_by_object("object-1") == [plan]
        assert _consume(store) == [
            {
                "step_id": "step-1",
                "status": "ok",
                "result": {"note": "safe"},
                "delivery_sla_state": "delivered",
            }
        ]

    created = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    updated = datetime(2026, 1, 3, 3, 4, tzinfo=timezone.utc)
    domain = DomainPlan(
        uuid="plan-uuid",
        parent_plan="parent-uuid",
        depth=2,
        goal="g",
        status="in_progress",
        steps=[DomainStep(id="step", kind="primitive", state="done", args={"a": 1})],
        origin="synthetic",
        source_ref="source",
        created_at=created,
        updated_at=updated,
        trace_id="trace-1",
        episode_ref=["episode-1"],
    )
    obj = domain.to_object()
    assert isinstance(obj, DomainObject)
    assert obj.uuid == domain.uuid and obj.source_ref == "source" and obj.created_at == created
    assert obj.payload["frontmatter"]["origin"] == "synthetic"
    assert obj.payload["frontmatter"]["updated"] == updated.isoformat()
    assert obj.payload["trace_id"] == "trace-1"
    assert obj.payload["episode_ref"] == ["episode-1"]
    assert DomainPlan.from_object(obj) == domain
    assert (
        DomainPlan.from_object(
            {
                "uuid": obj.uuid,
                "payload": obj.payload,
                "source_ref": obj.source_ref,
                "created_at": created,
            }
        )
        == domain
    )
    explicit = domain.to_object(origin="override", source_ref=None, created_at=updated)
    assert explicit.source_ref is None and explicit.created_at == updated
    assert explicit.payload["frontmatter"]["origin"] == "override"


def test_plan_persistence_failure_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    # Conversion must not resolve a store, publish or schedule work.
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("conversion caused an effect")

    monkeypatch.setattr("app.objects.ObjectStore.save_object", forbidden)
    monkeypatch.setattr("app.objects.insert_object_and_outbox", forbidden)
    monkeypatch.setattr("app.stores.plan_store.get_plan_store", forbidden)
    monkeypatch.setattr("app.orchestrator.runtime.Orchestrator.run_plan", forbidden)
    plain = DomainPlan(uuid="p", parent_plan=None, depth=0, goal="g", status="planned")
    assert plain.to_object().payload["episode_ref"] == "unbound"
    assert DomainPlan.from_object(plain.to_object()).uuid == "p"
    for payload in (
        None,
        [],
        "",
        0,
        {"plan": []},
        {"plan": None},
        {"plan": [], "goal": "outer-fallback", "steps": [{"id": "s", "kind": "primitive"}]},
        {"plan": {}, "frontmatter": []},
        {"plan": {"steps": {}}},
        {"plan": {"steps": None}},
        {"plan": ["bad"]},
        {"plan": {"steps": ["bad"]}},
        {"plan": {"depth": "bad"}},
        {"plan": {}, "episode_ref": ["ok", 1]},
        {"plan": {}, "frontmatter": {"created": "bad"}},
    ):
        with pytest.raises((ValueError, TypeError)):
            DomainPlan.from_object({"uuid": "p", "payload": payload})

    definitions = json.loads((ROOT / "schemas/_defs.schema.json").read_text())["$defs"]
    episode_schema = Draft202012Validator({"$defs": definitions, "$ref": "#/$defs/episode_ref"})
    for episode_ref in ("unbound", "pending", ["episode-1", "episode-2"]):
        assert episode_schema.is_valid(episode_ref)
        restored = DomainPlan.from_object(
            {"uuid": "p", "payload": {"plan": {"uuid": "p"}, "episode_ref": episode_ref}}
        )
        assert restored.to_object().payload["episode_ref"] == episode_ref
    assert (
        DomainPlan.from_object({"uuid": "p", "payload": {"plan": {"uuid": "p"}}}).episode_ref
        == "unbound"
    )
    for episode_ref in (None, "", "bogus", [], [""], ["episode-1", ""], [1], {}):
        assert not episode_schema.is_valid(episode_ref)
        with pytest.raises(ValueError, match="episode reference"):
            DomainPlan.from_object(
                {"uuid": "p", "payload": {"plan": {"uuid": "p"}, "episode_ref": episode_ref}}
            )
        # Direct construction and later mutation must not emit invalid provenance.
        direct = DomainPlan(
            uuid="p", parent_plan=None, depth=0, goal="g", status="planned", episode_ref=episode_ref
        )
        with pytest.raises(ValueError, match="episode reference"):
            direct.to_object()
    direct = DomainPlan(
        uuid="p", parent_plan=None, depth=0, goal="g", status="planned", episode_ref=["episode-1"]
    )
    direct.episode_ref.append("")
    with pytest.raises(ValueError, match="episode reference"):
        direct.to_object()

    store = MemoryPlanStore[Any]()
    first = Plan(
        id="p",
        meta=PlanMetadata(goal="g", source_object_uuid="o1", created_by="t"),
        trigger=PlanTrigger(event_type="test", event_id="e1"),
    )
    replacement = OtherPlan(
        id="p",
        meta=OtherMetadata(goal="g", source_object_uuid="o2", created_by="t"),
        trigger=OtherTrigger(event_type="test", event_id="e2"),
    )
    store.save(first)
    for malformed in (
        SimpleNamespace(id="p", trigger=None),
        SimpleNamespace(id="p", meta=None, trigger=None),
        SimpleNamespace(
            id="p",
            meta=SimpleNamespace(source_object_uuid=""),
            trigger=SimpleNamespace(event_id="e2"),
        ),
        SimpleNamespace(
            id="p",
            meta=SimpleNamespace(source_object_uuid="  "),
            trigger=SimpleNamespace(event_id="e2"),
        ),
        SimpleNamespace(id="", meta=first.meta, trigger=None),
        SimpleNamespace(id="p", meta=first.meta, trigger=SimpleNamespace(event_id=42)),
    ):
        with pytest.raises(ValueError):
            store.save(malformed)
        assert store.get("p") is first
        assert store.list_by_event("e1") == [first]
        assert store.list_by_object("o1") == [first]
    store.save(first)
    assert store.list_by_event("e1") == [first]
    store.save(replacement)
    store.save(replacement)
    assert store.get("p") is replacement
    assert store.list_by_event("e1") == []
    assert store.list_by_event("e2") == [replacement]
    assert store.list_by_object("o1") == []
    assert store.list_by_object("o2") == [replacement]
    replacement.trigger = None
    store.save(replacement)
    assert store.list_by_event("e2") == []
