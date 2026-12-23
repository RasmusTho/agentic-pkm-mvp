"""WSP reads queue admission through the outbox boundary, not the worker dispatcher."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.outbox.claims import QueueAdmissionUnavailable

REPO_ROOT = Path(__file__).resolve().parents[2]
VALID_CENSUS = {
    "unscoped": 0,
    "unprovable": 0,
    "global_rows": 0,
    "scoped": 0,
    "queue_state": 0,
    "scoped_bindings": [],
}


class ReplacementQueueAdmission:
    """A different queue implementation exposing the same small admission contract."""

    def __init__(self, *, configured=True, census=None, status=None) -> None:
        self.is_configured = configured
        self.census = VALID_CENSUS if census is None else census
        self.status = status or {
            "backend": "postgres",
            "scopes": {"binding-a": {"reconciliation_required": 0, "quarantined": 0}},
            "unadmitted_pending": 0,
        }
        self.configured_calls = 0
        self.census_calls = 0
        self.health_calls: list[bool] = []
        self.available_calls = 0

    def configured(self) -> bool:
        self.configured_calls += 1
        return self.is_configured

    def unadmitted_topics(self) -> tuple[str, ...]:
        return ("ingest.object.created",)

    def read_health(self, *, production_many_binding: bool) -> dict:
        self.health_calls.append(production_many_binding)
        return self.status

    def activation_census(self, _conn) -> dict:
        self.census_calls += 1
        if isinstance(self.census, Exception):
            raise self.census
        return self.census

    def require_available(self) -> None:
        self.available_calls += 1
        if not self.is_configured:
            raise QueueAdmissionUnavailable("replacement queue is unavailable")


class Registry:
    def __init__(self, snapshot) -> None:
        self.snapshot = snapshot
        self.advanced: list[dict] = []

    def load(self):
        return self.snapshot

    def advance_mvr06d_runtime_floor(self, *, classification, _capability):
        self.advanced.append(classification)
        return SimpleNamespace(revision=self.snapshot.revision + 1)


def snapshot(*, floor: bool = True):
    floors = {}
    if floor:
        floors["mvr05CutoverFence"] = {
            "schema": "agentic-pkm.mvr05-cutover-fence.v1",
            "all_old_scalar_clients_stopped": True,
        }
    return SimpleNamespace(revision=4, registrations={}, extensions={"runtimeFloors": floors})


def activate(registry, queue, monkeypatch, *, conn_factory=lambda: SimpleNamespace(close=lambda: None)):
    import app.instance.background_supervisor as supervisor_module
    import app.instance.many_binding_activation as activation

    monkeypatch.setattr(supervisor_module, "handoff_complete", lambda _snapshot: True)
    monkeypatch.setattr(activation, "many_binding_dispatch_enabled", lambda _snapshot: False)
    return activation.activate_many_binding_dispatch(
        registry,
        conn_factory=conn_factory,
        queue_admission=queue,
        _capability=object(),
    )


def test_queue_admission_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Health and activation consumers accept a provider swap with stable refusal semantics."""

    import app.api.routes.health as health_route
    import app.instance.background_supervisor as supervisor_module
    from app.outbox.claims import OutboxQueueAdmission

    registry_path = tmp_path / "instance-registry.json"
    registry_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(registry_path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(tmp_path / "ownership"))
    fake_registry = SimpleNamespace(read_existing=lambda: object())
    monkeypatch.setattr(supervisor_module, "VaultRegistryStore", lambda _path: fake_registry)
    monkeypatch.setattr(supervisor_module, "durable_background_state", lambda _snapshot: object())

    class Supervisor:
        production_many_binding = True

        def start_all(self):
            return None

        def health(self):
            return {"status": "healthy", "lifecycles": []}

    monkeypatch.setattr(
        supervisor_module.BackgroundLifecycleSupervisor,
        "for_runtime",
        classmethod(lambda _cls, **_kwargs: Supervisor()),
    )
    substitute = ReplacementQueueAdmission(
        status={
            "backend": "postgres",
            "scopes": {"binding-a": {"reconciliation_required": 0, "quarantined": 0}},
            "unadmitted_pending": 2,
        }
    )
    monkeypatch.setattr(OutboxQueueAdmission, "configured", lambda _self: False)
    real_entrypoint = health_route._background_lifecycle_health()
    assert real_entrypoint is not None
    assert real_entrypoint["queue"] == {"backend": "absent"}
    assert real_entrypoint["readiness"] == "healthy"

    monkeypatch.setattr(health_route, "OutboxQueueAdmission", lambda: substitute)
    health = health_route._background_lifecycle_health()
    assert health is not None
    assert health["queue"]["unadmitted_pending"] == 2
    assert health["readiness"] == "degraded"
    assert substitute.health_calls == [True]

    configured = ReplacementQueueAdmission()
    registry = Registry(snapshot())
    receipt = activate(registry, configured, monkeypatch)
    assert receipt["activated"] is True
    assert configured.census_calls == 1
    assert registry.advanced[0]["outbox"] == "postgres"

    absent = OutboxQueueAdmission()
    monkeypatch.setattr(absent, "configured", lambda: False)
    monkeypatch.setattr(
        absent,
        "activation_census",
        lambda _conn: pytest.fail("an absent queue must not read its census"),
    )
    absent_registry = Registry(snapshot())
    absent_receipt = activate(absent_registry, absent, monkeypatch)
    assert absent_receipt["activated"] is True
    assert absent_registry.advanced[0]["outbox"] == "absent"

    real_queue = OutboxQueueAdmission()
    assert "ingest.object.created" in real_queue.unadmitted_topics()
    from app.workers.many_binding_dispatch import effect_contract

    assert effect_contract("ingest.object.created") is None
    assert "unsupported.queue.topic" not in real_queue.unadmitted_topics()


def test_queue_admission_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Unclear queue state refuses activation/remediation before any durable effect."""

    import app.instance.background_supervisor as supervisor_module
    import app.instance.many_binding_activation as activation
    from app.outbox import claims as queue_admin

    missing_floor = ReplacementQueueAdmission()
    missing_registry = Registry(snapshot(floor=False))
    monkeypatch.setattr(activation, "many_binding_dispatch_enabled", lambda _snapshot: False)
    with pytest.raises(Exception, match="MVR-05"):
        activation.activate_many_binding_dispatch(
            missing_registry,
            queue_admission=missing_floor,
            _capability=object(),
        )
    assert missing_floor.configured_calls == 0
    assert missing_registry.advanced == []

    monkeypatch.setattr(supervisor_module, "handoff_complete", lambda _snapshot: True)
    failed_census = ReplacementQueueAdmission(census=RuntimeError("census unavailable"))
    failed_registry = Registry(snapshot())
    with pytest.raises(RuntimeError, match="census unavailable"):
        activate(failed_registry, failed_census, monkeypatch)
    assert failed_registry.advanced == []

    class Connection:
        def close(self):
            return None

    opened: list[bool] = []
    monkeypatch.setattr(queue_admin, "_open_conn", lambda: (opened.append(True) or Connection()))
    monkeypatch.setattr(queue_admin, "require_claim_schema", lambda _conn: None)
    monkeypatch.setattr(queue_admin, "quarantined_rows", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(queue_admin, "reissue_quarantined", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(queue_admin, "drop_quarantined", lambda *_args, **_kwargs: True)

    admitted = ReplacementQueueAdmission()
    lifecycle = SimpleNamespace(
        binding_id="binding-a",
        status="running",
        context=SimpleNamespace(context_id="context-a"),
        generation=3,
        binding_revision=5,
    )
    supervisor = SimpleNamespace(reconcile_all=lambda: [lifecycle])
    assert queue_admin.list_quarantined(queue_admission=admitted) == []
    assert queue_admin.reissue_quarantined_row(
        "row-a",
        vault_binding_id="binding-a",
        supervisor=supervisor,
        queue_admission=admitted,
    )["state"] == "reissued"
    assert queue_admin.drop_quarantined_row(
        "row-a", reason="operator decision", queue_admission=admitted
    )["state"] == "dropped"
    assert admitted.available_calls == 3
    assert len(opened) == 3

    class InconclusiveQueue(ReplacementQueueAdmission):
        def require_available(self) -> None:
            self.available_calls += 1
            raise QueueAdmissionUnavailable("queue readiness is inconclusive")

    refused = InconclusiveQueue()
    before_opened = len(opened)
    actions = (
        lambda: queue_admin.list_quarantined(queue_admission=refused),
        lambda: queue_admin.reissue_quarantined_row(
            "row-a",
            vault_binding_id="binding-a",
            supervisor=supervisor,
            queue_admission=refused,
        ),
        lambda: queue_admin.drop_quarantined_row(
            "row-a", reason="operator decision", queue_admission=refused
        ),
    )
    for action in actions:
        with pytest.raises(queue_admin.QueuedWorkAdminError, match="inconclusive"):
            action()
    assert refused.available_calls == 3
    assert len(opened) == before_opened

    # The real instance CLI entrypoint binds the outbox implementation and reaches the
    # same admission refusal before it can open a queue connection.
    import app.instance.runtime as runtime_module
    from app.outbox.claims import OutboxQueueAdmission

    monkeypatch.setattr(runtime_module, "VaultRegistryStore", lambda _path: SimpleNamespace())
    monkeypatch.setattr(runtime_module, "open_background_role_store", lambda _path: object())
    monkeypatch.setattr(
        OutboxQueueAdmission,
        "require_available",
        lambda _self: (_ for _ in ()).throw(
            QueueAdmissionUnavailable("queue readiness is inconclusive")
        ),
    )
    result = runtime_module._background_command(
        SimpleNamespace(
            command="background-queue-list",
            registry_path=tmp_path / "instance-registry.json",
            consumer="queue-admin",
        )
    )
    cli_receipt = json.loads(capsys.readouterr().out)
    assert result == 1
    assert cli_receipt["ok"] is False
    assert "inconclusive" in cli_receipt["error"]
    assert len(opened) == before_opened

    blocked_module = "app.workers.many_binding_dispatch"
    for path in (REPO_ROOT / "app" / "instance").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != blocked_module for alias in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert node.module != blocked_module, path
            elif isinstance(node, ast.Call) and node.args:
                call_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else None
                )
                if call_name in {"import_module", "__import__"}:
                    argument = node.args[0]
                    assert not (
                        isinstance(argument, ast.Constant)
                        and argument.value == blocked_module
                    ), path

    script = "\n".join(
        (
            "import builtins",
            "real_import = builtins.__import__",
            "def guarded(name, *args, **kwargs):",
            f"    if name == {blocked_module!r} or name.startswith({(blocked_module + '.')!r}):",
            "        raise AssertionError('instance reached worker dispatcher')",
            "    return real_import(name, *args, **kwargs)",
            "builtins.__import__ = guarded",
            "import app.instance.background_supervisor",
            "import app.instance.many_binding_activation",
            "import app.instance.runtime",
        )
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
