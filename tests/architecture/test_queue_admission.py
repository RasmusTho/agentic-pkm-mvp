"""WSP reads queue admission through the outbox boundary, not the worker dispatcher."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.outbox.claims import QueueAdmissionUnavailable

REPO_ROOT = Path(__file__).resolve().parents[2]
BLOCKED_WORKER_MODULE = "app.workers.many_binding_dispatch"
VALID_SCOPE_COUNTS = {
    "pending": 0,
    "claimed": 0,
    "effect_pending": 0,
    "reconciliation_required": 0,
    "quarantined": 0,
}
VALID_CENSUS = {
    "unscoped": 0,
    "unprovable": 0,
    "global_rows": 0,
    "scoped": 0,
    "queue_state": 0,
    "scoped_bindings": [],
}


def _literal_fromlist(node: ast.AST | None) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return {
            item.value
            for item in node.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
    return set()


def _is_blocked_dynamic_import(node: ast.Call, dynamic_names: set[str]) -> bool:
    if not node.args:
        return False
    call_name = (
        node.func.id
        if isinstance(node.func, ast.Name)
        else node.func.attr
        if isinstance(node.func, ast.Attribute)
        else None
    )
    if call_name not in dynamic_names:
        return False
    module_arg = node.args[0]
    if not isinstance(module_arg, ast.Constant) or not isinstance(module_arg.value, str):
        return False
    module_name = module_arg.value
    fromlist_node = next(
        (keyword.value for keyword in node.keywords if keyword.arg == "fromlist"), None
    )
    if fromlist_node is None and call_name == "__import__" and len(node.args) > 3:
        fromlist_node = node.args[3]
    fromlist = _literal_fromlist(fromlist_node)
    if module_name == BLOCKED_WORKER_MODULE or module_name.startswith(f"{BLOCKED_WORKER_MODULE}."):
        return True
    if BLOCKED_WORKER_MODULE.startswith(f"{module_name}."):
        next_module = BLOCKED_WORKER_MODULE[len(module_name) + 1 :].split(".", 1)[0]
        return next_module in fromlist
    return False


class ReplacementQueueAdmission:
    """A different queue implementation exposing the same small admission contract."""

    def __init__(self, *, configured=True, census=None, status=None) -> None:
        self.is_configured = configured
        self.census = VALID_CENSUS if census is None else census
        self.status = status or {
            "backend": "postgres",
            "scopes": {"binding-a": dict(VALID_SCOPE_COUNTS)},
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


def activate(
    registry, queue, monkeypatch, *, conn_factory=lambda: SimpleNamespace(close=lambda: None)
):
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
    import app.outbox.claims as outbox_claims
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
            "scopes": {"binding-a": dict(VALID_SCOPE_COUNTS)},
            "unadmitted_pending": 2,
        }
    )
    monkeypatch.setattr(OutboxQueueAdmission, "configured", lambda _self: False)
    real_entrypoint = health_route._background_lifecycle_health()
    assert real_entrypoint is not None
    assert real_entrypoint["queue"] == {"backend": "absent"}
    assert real_entrypoint["readiness"] == "healthy"

    # Before many-binding activation, the singleton path still proves a configured
    # database connection exists but does not require the MVR-06D claim schema yet.
    monkeypatch.setattr(Supervisor, "production_many_binding", False)
    monkeypatch.setattr(OutboxQueueAdmission, "configured", lambda _self: True)
    monkeypatch.setattr(
        outbox_claims,
        "_open_conn",
        lambda: (_ for _ in ()).throw(RuntimeError("queue database unavailable")),
    )
    unavailable_singleton = health_route._background_lifecycle_health()
    assert unavailable_singleton is not None
    assert unavailable_singleton["queue"] == {
        "backend": "postgres",
        "status": "unavailable",
    }
    assert unavailable_singleton["readiness"] == "degraded"

    class ReadOnlyConnection:
        closed = False

        def close(self):
            self.closed = True

    singleton_connection = ReadOnlyConnection()
    monkeypatch.setattr(outbox_claims, "_open_conn", lambda: singleton_connection)
    monkeypatch.setattr(
        outbox_claims,
        "require_claim_schema",
        lambda _conn: pytest.fail("singleton readiness must not require MVR-06D columns"),
    )
    available_singleton = health_route._background_lifecycle_health()
    assert available_singleton is not None
    assert available_singleton["queue"] == {
        "backend": "postgres",
        "scopes": {},
        "unadmitted_pending": 0,
    }
    assert available_singleton["readiness"] == "healthy"
    assert singleton_connection.closed

    monkeypatch.setattr(Supervisor, "production_many_binding", True)
    many_binding_connection = ReadOnlyConnection()
    monkeypatch.setattr(outbox_claims, "_open_conn", lambda: many_binding_connection)
    monkeypatch.setattr(outbox_claims, "require_claim_schema", lambda _conn: None)
    monkeypatch.setattr(
        outbox_claims,
        "disposition_counts",
        lambda _conn: {"binding-a": dict(VALID_SCOPE_COUNTS)},
    )
    monkeypatch.setattr(outbox_claims, "pending_topic_count", lambda _conn, _topics: 0)
    healthy_postgres = health_route._background_lifecycle_health()
    assert healthy_postgres is not None
    assert healthy_postgres["queue"] == {
        "backend": "postgres",
        "scopes": {"binding-a": dict(VALID_SCOPE_COUNTS)},
        "unadmitted_pending": 0,
    }
    assert healthy_postgres["readiness"] == "healthy"
    assert many_binding_connection.closed

    incomplete_counts = dict(VALID_SCOPE_COUNTS)
    incomplete_counts.pop("pending")
    negative_counts = dict(VALID_SCOPE_COUNTS)
    negative_counts["pending"] = -1
    boolean_counts = dict(VALID_SCOPE_COUNTS)
    boolean_counts["claimed"] = True
    unavailable_statuses = (
        {"backend": "postgres", "status": "unavailable"},
        {"backend": "postgres", "status": "indeterminate"},
        {"backend": "unknown", "scopes": {}, "unadmitted_pending": 0},
        {"backend": "postgres"},
        {"backend": "postgres", "scopes": {}},
        {"backend": "postgres", "unadmitted_pending": 0},
        {
            "backend": "postgres",
            "scopes": {"binding-a": incomplete_counts},
            "unadmitted_pending": 0,
        },
        {
            "backend": "postgres",
            "scopes": {"binding-a": negative_counts},
            "unadmitted_pending": 0,
        },
        {
            "backend": "postgres",
            "scopes": {"binding-a": boolean_counts},
            "unadmitted_pending": 0,
        },
        {
            "backend": "postgres",
            "scopes": {"binding-a": dict(VALID_SCOPE_COUNTS)},
            "unadmitted_pending": -1,
        },
    )
    for status in unavailable_statuses:
        unavailable_provider = ReplacementQueueAdmission(status=status)
        monkeypatch.setattr(
            health_route, "OutboxQueueAdmission", lambda provider=unavailable_provider: provider
        )
        unhealthy_replacement = health_route._background_lifecycle_health()
        assert unhealthy_replacement is not None
        assert unhealthy_replacement["queue"] == {
            "backend": "postgres",
            "status": "unavailable",
        }
        assert unhealthy_replacement["readiness"] == "degraded"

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
    assert (
        queue_admin.reissue_quarantined_row(
            "row-a",
            vault_binding_id="binding-a",
            supervisor=supervisor,
            queue_admission=admitted,
        )["state"]
        == "reissued"
    )
    assert (
        queue_admin.drop_quarantined_row(
            "row-a", reason="operator decision", queue_admission=admitted
        )["state"]
        == "dropped"
    )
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

    # Grimp resolves qualified, fromlist, and relative imports to the actual imported
    # submodule. The temporary source fixture proves all three forms are visible.
    from scripts import package_registry

    report = package_registry.cycle_report(package_registry.load_registry(), REPO_ROOT)
    module_edges = {tuple(edge) for edge in report["all_app_module_edges"]}
    assert not any(
        source == "app.instance" or source.startswith("app.instance.")
        for source, target in module_edges
        if target == BLOCKED_WORKER_MODULE
    )

    fixture_root = tmp_path / "reverse-import-graph"
    fixture_sources = {
        "app/__init__.py": "",
        "app/instance/__init__.py": "",
        "app/workers/__init__.py": "",
        "app/workers/many_binding_dispatch.py": "class ManyBindingDispatcher: pass\n",
        "app/instance/fromlist_import.py": "from app.workers import many_binding_dispatch\n",
        "app/instance/relative_import.py": "from ..workers import many_binding_dispatch\n",
        "app/instance/qualified_import.py": (
            "import app.workers.many_binding_dispatch as many_binding_dispatch\n"
        ),
    }
    for relative, content in fixture_sources.items():
        path = fixture_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    fixture_report = package_registry.cycle_report(package_registry.load_registry(), fixture_root)
    fixture_edges = {tuple(edge) for edge in fixture_report["all_app_module_edges"]}
    assert {
        ("app.instance.fromlist_import", BLOCKED_WORKER_MODULE),
        ("app.instance.relative_import", BLOCKED_WORKER_MODULE),
        ("app.instance.qualified_import", BLOCKED_WORKER_MODULE),
    } <= fixture_edges

    dynamic_import_names = {"__import__", "import_module"}
    for path in (REPO_ROOT / "app" / "instance").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module == "importlib" and alias.name == "import_module":
                        dynamic_import_names.add(alias.asname or alias.name)
                    elif node.module == "builtins" and alias.name == "__import__":
                        dynamic_import_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Call):
                assert not _is_blocked_dynamic_import(node, dynamic_import_names), path

    guard_lines = (
        "import builtins",
        "real_import = builtins.__import__",
        "def guarded(name, *args, **kwargs):",
        "    fromlist = kwargs.get('fromlist')",
        "    if len(args) > 2:",
        "        fromlist = args[2]",
        f"    blocked = {BLOCKED_WORKER_MODULE!r}",
        "    suffix = blocked[len(name) + 1:].split('.', 1)[0] if blocked.startswith(name + '.') else None",
        "    if name == blocked or name.startswith(blocked + '.') or (suffix and suffix in (fromlist or ())):",
        "        raise AssertionError('instance reached worker dispatcher')",
        "    return real_import(name, *args, **kwargs)",
        "builtins.__import__ = guarded",
    )
    script = "\n".join(
        (
            *guard_lines,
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

    negative_result = subprocess.run(
        [
            sys.executable,
            "-c",
            "\n".join((*guard_lines, "from app.workers import many_binding_dispatch")),
        ],
        cwd=fixture_root,
        env={**os.environ, "PYTHONPATH": str(fixture_root)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert negative_result.returncode != 0
    assert "instance reached worker dispatcher" in negative_result.stderr
