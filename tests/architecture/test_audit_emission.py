"""Exercise the shared audit owner and a substitute through unchanged producers."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.a2a.events import emit_agent_error_event, emit_agent_request_event, emit_agent_response_event, send_agent_request
from app.a2a.schema import new_error, new_request, new_response
from app.events.provenance import EventProvenance
import app.db.audit as owner
from app.stores.memory import MemoryRelationIndex
from app.stores.relation_candidates import RelationCandidate, register_relation_candidates
from scripts import package_registry as registry

pytestmark = pytest.mark.not_pg
ROOT = Path(__file__).resolve().parents[2]


class RecordingIndex(MemoryRelationIndex):
    def __init__(self, timeline: list) -> None:
        super().__init__()
        self.timeline = timeline

    def link(self, src: UUID, dst: UUID, *, rel: str, payload: dict | None = None) -> None:
        super().link(src, dst, rel=rel, payload=payload)
        self.timeline.append(("link", src, dst, rel, payload))


def _imports(source: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_audit_backend_hint_tracks_resolver_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.stores as stores
    import app.stores.pg as pg_store
    import psycopg

    probes: list[str] = []
    resets: list[bool] = []
    monkeypatch.setattr(stores, "_require_pg_reachable", lambda dsn: probes.append(dsn))
    monkeypatch.setattr(pg_store, "truncate_pg_tables", lambda: resets.append(True))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: pytest.fail("unexpected connection"))
    monkeypatch.delenv("STORE_BACKEND", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:synthetic@127.0.0.1:1/synthetic")
    stores.reset_store_backends()
    assert owner.resolved_store_backend_hint() is None
    assert stores.resolve_store_backend() == "pg"
    assert owner.resolved_store_backend_hint() == stores.resolved_store_backend_hint() == "pg"
    assert len(probes) == 1
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:synthetic@127.0.0.1:2/synthetic")
    assert owner.resolved_store_backend_hint() is None
    assert len(probes) == 1
    stores.reset_store_backends()
    assert owner.resolved_store_backend_hint() is None
    assert len(resets) == 2 and len(probes) == 1


def test_audit_emission_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.base.audit import _audit_ring_snapshot, audit_log
    from app.services.audit import audit_event
    from app.a2a import events
    from app.stores import relation_candidates

    assert audit_log is owner.audit_log and _audit_ring_snapshot is owner._audit_ring_snapshot
    from app.services.audit import AuditEmitter, audit_log as public_audit_log

    assert audit_event is owner.audit_event
    assert AuditEmitter is owner.AuditEmitter and public_audit_log is owner.audit_log
    assert events.audit_log is relation_candidates.audit_log is owner.audit_log
    for path in ("app/db/audit.py", "app/db/store_backend_hint.py"):
        imports = _imports((ROOT / path).read_text())
        assert not any(
            name == prefix or name.startswith(prefix + ".")
            for name in imports for prefix in ("app.stores", "app.agents", "app.services")
        )
    for path, importer in (("app/a2a/events.py", "app.a2a.events"),
                           ("app/stores/relation_candidates.py", "app.stores.relation_candidates")):
        source = (ROOT / path).read_text()
        assert not any(name == "app.agents" or name.startswith("app.agents.") for name in _imports(source))
        injected = _imports(source + "\nfrom app.agents.base.audit import audit_log\n")
        rule = registry.violated_rule(registry.load_registry(), importer, "app.agents.base.audit")
        assert rule is not None and "app.agents.base.audit" in injected
        assert (rule, importer, "app.agents.base.audit") not in {
            (entry.rule, entry.importer, entry.imported) for entry in registry.load_registry().baseline
        }

    subprocess.run(
        [sys.executable, "-c", "import sys, app.a2a.events, app.stores.relation_candidates; "
         "assert not any(k == 'app.agents' or k.startswith('app.agents.') for k in sys.modules)"],
        cwd=ROOT, check=True,
    )
    monkeypatch.setattr(owner, "_AUDIT_CACHE", [])
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setattr(owner, "_configured_event_provenance", lambda: EventProvenance("synthetic", "master", "test"))
    timeline: list = []
    persisted: list[dict] = []

    def record_persistence(**kwargs: object) -> None:
        persisted.append(kwargs)
        timeline.append(("audit", kwargs["event"]))

    monkeypatch.setattr(owner, "audit_event", record_persistence)
    src, dst = uuid4(), uuid4()
    candidates = [
        RelationCandidate(str(dst), "supports", "frontmatter.supports", "evidence"),
        RelationCandidate(str(dst), "supports", "body.see_also"),
        RelationCandidate("invalid", "extends", "body.extends"),
    ]
    request = new_request(sender="sender", recipient="recipient", intent="review", payload={"x": 1},
                          correlation_id="correlation", trace_id="trace")
    response = new_response(sender="recipient", recipient="sender", status="partial",
                            correlation_id="correlation", trace_id="trace")
    error = new_error(sender="recipient", recipient="sender", error_type="failure", error_message="unavailable",
                      correlation_id="correlation", trace_id="trace")

    def produce(index: RecordingIndex, **options: object) -> None:
        assert register_relation_candidates(src, candidates, relation_index=index, **options) == (1, 1)
        emit_agent_request_event(request, object_id=str(src), **options)
        emit_agent_response_event(response, object_id=str(src), **options)
        emit_agent_error_event(error, object_id=str(src), **options)
        assert index.neighbors(src, rel="supports") == [dst]

    before = len(owner._audit_ring_snapshot())
    produce(RecordingIndex(timeline))
    real_timeline = list(timeline)
    lines = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(lines) == 5
    assert [line["event_type"] for line in lines] == [
        "relation.added", "relation.missing", "agent.request.created", "agent.response.created", "agent.error.created"
    ]
    assert all(line["instance_id"] == "synthetic" for line in lines)
    assert owner._audit_ring_snapshot()[before:] == lines
    assert [line["trace_id"] for line in lines] == [None, None, "trace", "trace", "trace"]
    facts = [{"object_id": line["payload"]["object_id"], "agent": line["payload"]["agent"],
              "action": line["event_type"], "trace_id": line["trace_id"],
              "details": line["payload"]["details"]} for line in lines]
    assert persisted == [{"event": fact["action"], "object_id": fact["object_id"], "agent": fact["agent"],
                          "trace_id": fact["trace_id"] or "", "extra": fact["details"]} for fact in facts]

    timeline.clear()
    substituted: list[dict] = []

    def substitute(**kwargs: object) -> None:
        substituted.append(kwargs)
        timeline.append(("audit", kwargs["action"]))

    produce(RecordingIndex(timeline), audit=substitute)
    assert substituted == facts
    assert timeline == real_timeline
    assert len((tmp_path / "audit.jsonl").read_text().splitlines()) == 5
    assert facts[0] == {"object_id": str(src), "agent": "promotion-gate", "action": "relation.added",
                        "trace_id": None, "details": {"dst": str(dst), "rel": "supports", "source": "frontmatter.supports"}}
    assert facts[1]["details"] == {"target": "invalid", "rel": "extends", "source": "body.extends"}
    for fact, message in zip(facts[2:], (request, response, error)):
        assert fact["agent"] == message.sender and fact["trace_id"] == message.trace_id
        assert fact["details"]["message_id"] == str(message.id)
        assert fact["details"]["correlation_id"] == message.correlation_id
        assert fact["details"]["trace_id"] == message.trace_id
    assert facts[2]["details"]["intent"] == "review" and facts[2]["details"]["payload_size"] == 1
    assert facts[3]["details"]["status"] == "partial"
    assert facts[4]["details"]["error_type"] == "failure"
    sent = send_agent_request(sender="sender", recipient="recipient", trace_id="sent-trace")
    assert json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])["payload"]["details"]["message_id"] == str(sent.id)


def test_audit_emission_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "disabled.jsonl"))
    monkeypatch.setenv("STORE_BACKEND", "memory")
    src, dst = uuid4(), uuid4()
    candidate = RelationCandidate(str(dst), "supports", "frontmatter.supports")
    timeline: list = []
    index = RecordingIndex(timeline)
    request = new_request(sender="sender", recipient="recipient", trace_id="trace")
    assert register_relation_candidates(src, [candidate, candidate], relation_index=index, audit=None) == (1, 0)
    emit_agent_request_event(request, audit=None)
    assert len(timeline) == 1 and not (tmp_path / "disabled.jsonl").exists()

    def failing(**kwargs: object) -> None:
        timeline.append(("failed", kwargs))
        raise RuntimeError("delivery failed")

    timeline.clear()
    index = RecordingIndex(timeline)
    with pytest.raises(RuntimeError, match="delivery failed"):
        register_relation_candidates(src, [candidate, candidate], relation_index=index, audit=failing)
    assert index.neighbors(src, rel="supports") == [dst]
    assert [entry[0] for entry in timeline] == ["link", "failed"]
    assert timeline[1][1] == {"object_id": str(src), "agent": "promotion-gate", "action": "relation.added",
                              "trace_id": None, "details": {"dst": str(dst), "rel": "supports", "source": "frontmatter.supports"}}
    timeline.clear()
    emit_agent_request_event(request, audit=failing)
    assert len(timeline) == 1 and timeline[0][1]["action"] == "agent.request.created"
    assert "Failed to emit A2A audit event" in caplog.text

    class UncertainIndex(RecordingIndex):
        def link(self, src: UUID, dst: UUID, *, rel: str, payload: dict | None = None) -> None:
            super().link(src, dst, rel=rel, payload=payload)
            raise RuntimeError("commit receipt lost")

    timeline.clear()
    uncertain = UncertainIndex(timeline)
    with pytest.raises(RuntimeError, match="commit receipt lost"):
        register_relation_candidates(src, [candidate, candidate], relation_index=uncertain, audit=failing)
    assert uncertain.neighbors(src, rel="supports") == [dst]
    assert [entry[0] for entry in timeline] == ["link"]
