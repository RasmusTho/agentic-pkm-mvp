from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from app.events.models import new_event
from app.events.provenance import EventProvenance
from app.events.schema import make_outbox_event
from app.outbox.durable import serialize_outbox_record
from app.outbox.events import emit_index_object_embedded
from scripts import package_registry as pr

REPO_ROOT = Path(__file__).resolve().parents[2]


def _reachable(edges: set[tuple[str, str]], source: str, target: str) -> bool:
    pending = [source]
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current == target:
            return True
        if current in visited:
            continue
        visited.add(current)
        pending.extend(right for left, right in edges if left == current)
    return False


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _reverse_import_fixture(root: Path) -> pr.Registry:
    for package in ("events", "settings"):
        _write(root, f"app/{package}/__init__.py", "")
    _write(root, "app/events/models.py", "class Event: ...\n")
    _write(root, "app/events/bus.py", "from app.events.models import Event\n")
    _write(root, "app/settings/runtime.py", "from app.events.bus import emit\n")
    return pr.Registry(
        packages={
            "events": pr.Package("events", "foundation", "canonical", "EBF", ""),
            "settings": pr.Package("settings", "execution", "canonical", "GOV", ""),
        },
        baseline=(),
    )


def test_event_provenance_contract(tmp_path: Path) -> None:
    production_report = pr.cycle_report(pr.load_registry(), REPO_ROOT)
    production_edges = {tuple(edge) for edge in production_report["module_graph"]["edges"]}
    for module in ("app.events.models", "app.events.schema"):
        assert not _reachable(production_edges, module, "app.settings.runtime")
        source = (REPO_ROOT / Path(*module.split("."))).with_suffix(".py").read_text(encoding="utf-8")
        assert "get_settings_bundle" not in source
        assert "importlib" not in source
        assert "__import__" not in source

    configs = (
        SimpleNamespace(id="home", role="master", environment="prod"),
        SimpleNamespace(id="work-laptop", role="satellite", environment="dev"),
    )
    producer_records: list[tuple[dict, dict]] = []
    for index, config in enumerate(configs):
        provenance = EventProvenance.from_instance(config)
        assert provenance is not None
        event = new_event(
            event_type="runtime.test",
            event_id=f"event-{index}",
            trace_id=f"trace-{index}",
            payload={"index": index},
            meta={"producer": "fixture"},
            event_provenance=provenance,
        )
        outbox = make_outbox_event(
            "runtime.test",
            source="fixture",
            trace_id=f"trace-{index}",
            payload={"index": index},
            meta={"producer": "fixture"},
            event_provenance=provenance,
        )
        event_record = serialize_outbox_record(event)
        outbox_record = serialize_outbox_record(outbox)
        assert event_record is not None and outbox_record is not None
        assert event_record["event_id"] == f"event-{index}"
        assert event_record["trace_id"] == f"trace-{index}"
        assert event_record["instance_id"] == config.id
        assert outbox_record["trace_id"] == f"trace-{index}"
        assert re.fullmatch(r"[0-9a-f]{32}", outbox_record["event_id"])
        assert outbox_record["meta"]["producer"] == "fixture"
        assert outbox_record["meta"]["instance_provenance"] == {
            "instance_id": config.id,
            "instance_role": config.role,
            "environment": config.environment,
        }
        producer_records.append((event_record, outbox_record))

    assert producer_records[0][0]["instance_id"] != producer_records[1][0]["instance_id"]
    assert producer_records[0][1]["meta"]["instance_provenance"] != producer_records[1][1]["meta"]["instance_provenance"]
    assert producer_records[0][1]["event_id"] != producer_records[1][1]["event_id"]
    assert list(tmp_path.iterdir()) == []

    fixture_root = tmp_path / "injected-import"
    fixture_registry = _reverse_import_fixture(fixture_root)
    before = pr.cycle_report(fixture_registry, fixture_root)
    assert before["module_graph"]["largest_component_size"] == 0
    _write(
        fixture_root,
        "app/events/models.py",
        "class Event: ...\nfrom app.settings.runtime import get_settings_bundle\n",
    )
    after = pr.cycle_report(fixture_registry, fixture_root)
    injected_edge = ("app.events.models", "app.settings.runtime")
    after_edges = {tuple(edge) for edge in after["module_graph"]["edges"]}
    assert injected_edge in after_edges
    assert after["module_graph"]["largest_component_size"] == 3
    assert any(
        {"app.events.models", "app.events.bus", "app.settings.runtime"}.issubset(component["members"])
        for component in after["module_graph"]["components"]
    )
    assert pr.violated_rule(fixture_registry, *injected_edge) == "foundation-leaf"


def test_event_provenance_failure_boundary(tmp_path: Path, monkeypatch) -> None:
    absent = EventProvenance.from_instance(None)
    invalid_id = EventProvenance.from_instance(SimpleNamespace(id=None, role="master", environment="prod"))
    invalid_role = EventProvenance.from_instance(SimpleNamespace(id="test-instance", role="invalid", environment="dev"))
    def unavailable_bundle():
        raise RuntimeError("settings unavailable")

    unreadable = EventProvenance.from_bundle_getter(unavailable_bundle)
    assert absent is None
    assert invalid_id is None
    assert unreadable is None
    assert invalid_role is not None and invalid_role.instance_id == "test-instance"
    assert invalid_role.as_metadata() is None

    fallback_event = new_event(event_type="runtime.absent", event_provenance=absent)
    absent_outbox = make_outbox_event("runtime.absent", source="test", event_provenance=absent)
    assert fallback_event.instance_id == "home"
    assert absent_outbox.meta == {"version": "1.0"}

    invalid_event = new_event(event_type="runtime.invalid", event_provenance=invalid_role)
    invalid_outbox = make_outbox_event("runtime.invalid", source="test", event_provenance=invalid_role)
    assert invalid_event.instance_id == "test-instance"
    assert invalid_outbox.meta == {"version": "1.0"}

    first = EventProvenance.from_instance(SimpleNamespace(id="first", role="master", environment="test"))
    second = EventProvenance.from_instance(SimpleNamespace(id="second", role="satellite", environment="dev"))
    assert first is not None and second is not None
    first_event = new_event(event_type="runtime.reload", event_provenance=first)
    second_event = new_event(event_type="runtime.reload", event_provenance=second)
    assert (first_event.instance_id, second_event.instance_id) == ("first", "second")

    explicit = new_event(
        event_type="runtime.override",
        instance_id="caller-instance",
        event_provenance=second,
    )
    explicit_meta = make_outbox_event(
        "runtime.override",
        source="test",
        meta={
            "instance_provenance": {
                "instance_id": "caller-instance",
                "instance_role": "master",
                "environment": "test",
            }
        },
        event_provenance=second,
    )
    assert explicit.instance_id == "caller-instance"
    assert explicit_meta.meta["instance_provenance"]["instance_id"] == "caller-instance"

    outbox_path = tmp_path / "index-outbox.jsonl"
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(outbox_path))
    object_ids = ("10000000-0000-0000-0000-000000000001", "10000000-0000-0000-0000-000000000002")
    emit_index_object_embedded(object_id=object_ids[0], event_provenance=first)
    emit_index_object_embedded(object_id=object_ids[1], event_provenance=second)
    records = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines()]
    assert [record["meta"]["instance_provenance"]["instance_id"] for record in records] == ["first", "second"]
    assert all(re.fullmatch(r"[0-9a-f]{32}", record["trace_id"]) for record in records)
    assert len({record["trace_id"] for record in records}) == 2
    assert len({record["event_id"] for record in records}) == 2
    assert all(record["uuid"] == record["payload"]["object_id"] for record in records)
