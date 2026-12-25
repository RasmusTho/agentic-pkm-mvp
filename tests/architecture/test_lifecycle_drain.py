"""Binding recovery injects execution effects at its real composition boundary."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from app.instance.runtime import BindingLifecycleOperations
from app.instance.vault_registry import CapabilityNotReadyError


def _alternative_scan(vault_root: Path) -> dict[str, float]:
    """Independent iterator implementation of the watcher Markdown scan contract."""

    from app.services.companion_note import is_companion_path
    from app.vault.manager import iter_vault_markdown_files
    from app.vault.paths import resolve_vault_system_dir_rel_or_default

    system_dir = resolve_vault_system_dir_rel_or_default(vault_root)
    observed: dict[str, float] = {}
    for path in sorted(iter_vault_markdown_files(vault_root)):
        try:
            relative = path.relative_to(vault_root)
        except Exception:
            continue
        if is_companion_path(path, vault_root, configured_system_dir=system_dir):
            continue
        if relative.parts and relative.parts[0] == "System" and relative.parts[1:2] == (
            "Metadata",
        ):
            continue
        if relative.parts and relative.parts[0] == "_system":
            continue
        try:
            observed[str(relative)] = path.stat().st_mtime
        except Exception:
            continue
    return observed


def _alternative_payload(
    *,
    vault_root: Path,
    relative_path: Path,
    mtime: float,
    content_hash: str | None,
    watcher: str,
) -> dict[str, object]:
    """Build the same watcher payload through a separate provider implementation."""

    payload: dict[str, object] = {
        "vault_path": str(vault_root / relative_path),
        "relative_path": str(relative_path),
        "mtime": mtime,
        "hash": content_hash,
        "watcher": watcher,
    }
    try:
        data = (vault_root / relative_path).read_bytes()
        if content_hash and hashlib.sha256(data).hexdigest() == content_hash:
            from app.episode_debrief.evidence import commitment_content_fingerprint
            from scripts.yaml_roundtrip import load_frontmatter

            fields, body = load_frontmatter(data.decode("utf-8"))
            payload["extensions"] = {
                "episode_debrief_content_fingerprint": commitment_content_fingerprint(
                    fields, body
                )
            }
    except (OSError, UnicodeError, ValueError):
        pass
    return payload


class _SyntheticDrainQueue:
    """Independent in-memory outbox with explicit claim/effect/terminal recording."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.effects: list[tuple[str, str, str]] = []

    def write(
        self,
        event: Any,
        *,
        idempotency_key: str,
        vault_binding_id: str | None,
        producer: str | None,
        **_kwargs: Any,
    ) -> str:
        if not idempotency_key or not vault_binding_id:
            raise AssertionError("synthetic queue requires a stable key and binding")
        if idempotency_key in self.rows:
            return ""
        self.rows[idempotency_key] = {
            "id": idempotency_key,
            "vault_binding_id": vault_binding_id,
            "payload": dict(event.payload),
            "producer": producer,
            "phase": "pending",
        }
        return idempotency_key

    def seed(self, row_id: str, binding_id: str, payload: dict[str, Any] | None = None) -> None:
        self.rows[row_id] = {
            "id": row_id,
            "vault_binding_id": binding_id,
            "payload": dict(payload or {}),
            "producer": "synthetic.transfer-source",
            "phase": "pending",
        }

    def pending_transfer_rows(
        self, binding_id: str, *, include_compatibility: bool = False
    ) -> list[dict[str, Any]]:
        from app.instance.binding_ids import COMPATIBILITY_BINDING_ID

        eligible = {binding_id}
        if include_compatibility:
            eligible.add(COMPATIBILITY_BINDING_ID)
        return [
            dict(row)
            for row in sorted(self.rows.values(), key=lambda item: str(item["id"]))
            if row["phase"] != "terminal" and row["vault_binding_id"] in eligible
        ]

    def _apply(self, row: dict[str, Any], provider: str) -> None:
        if row["phase"] == "terminal":
            return
        self.effects.append((str(row["id"]), str(row["vault_binding_id"]), provider))
        row["phase"] = "terminal"

    def production_worker_tick(
        self, *, vault_root: Path, _eligible_binding_ids: tuple[str, ...] | None = None,
        handlers: Any,
    ) -> Any:
        assert handlers is not None
        del vault_root
        from app.workers.outbox_worker import WorkerTickResult

        eligible = set(_eligible_binding_ids or ())
        pending = [
            row
            for row in sorted(self.rows.values(), key=lambda item: str(item["id"]))
            if row["phase"] != "terminal"
            and (not eligible or row["vault_binding_id"] in eligible)
        ]
        if not pending:
            return WorkerTickResult(state="idle", processed=0)
        row_id = str(pending[0]["id"])
        self._apply(self.rows[row_id], "production-worker")
        return WorkerTickResult(state="processed", processed=1)

    def alternate_drain(
        self, *, vault_root: Path, binding_id: str, include_compatibility: bool = False
    ) -> dict[str, Any]:
        del vault_root
        pending = self.pending_transfer_rows(
            binding_id, include_compatibility=include_compatibility
        )
        terminal: list[str] = []
        for row in pending:
            row_id = str(row["id"])
            self._apply(self.rows[row_id], "alternate-provider")
            terminal.append(row_id)
        return {
            "schema": "binding-transfer-drain.v1",
            "source_binding_id": binding_id,
            "terminal_row_ids": terminal,
            "unsettled": len(
                self.pending_transfer_rows(
                    binding_id, include_compatibility=include_compatibility
                )
            ),
        }


def _install_synthetic_outbox(
    monkeypatch: pytest.MonkeyPatch, active_queue: list[_SyntheticDrainQueue | None]
) -> None:
    from app.outbox import durable
    from app.services import outbox as outbox_service
    from app.workers import outbox_worker

    def write(event: Any, *args: Any, **kwargs: Any) -> str:
        del args
        queue = active_queue[0]
        if queue is None:
            raise AssertionError("synthetic outbox has no active isolated queue")
        return queue.write(event, **kwargs)

    def pending(binding_id: str, *, include_compatibility: bool = False) -> list[dict[str, Any]]:
        queue = active_queue[0]
        if queue is None:
            raise AssertionError("synthetic outbox has no active isolated queue")
        return queue.pending_transfer_rows(
            binding_id, include_compatibility=include_compatibility
        )

    def worker_tick(**kwargs: Any) -> Any:
        queue = active_queue[0]
        if queue is None:
            raise AssertionError("synthetic outbox has no active isolated queue")
        return queue.production_worker_tick(**kwargs)

    monkeypatch.setattr(outbox_service, "write_outbox_event", write)
    monkeypatch.setattr(durable, "pending_transfer_rows", pending)
    monkeypatch.setattr(durable, "queue_configured", lambda: False)
    monkeypatch.setattr(outbox_worker, "run_once", worker_tick)


def _traced_operations(
    operations: BindingLifecycleOperations, trace: dict[str, list[Any]]
) -> BindingLifecycleOperations:
    def scan(root: Path) -> dict[str, float]:
        result = dict(operations.scan_markdown_files(root))
        trace["scanned_paths"].append(tuple(sorted(result)))
        return result

    def payload(**kwargs: Any) -> dict[str, object]:
        result = dict(operations.ingest_changed_payload(**kwargs))
        trace["payloads"].append(result)
        return result

    def drain(**kwargs: Any) -> dict[str, Any]:
        trace["drains"].append(
            {
                "vault_root": str(Path(kwargs["vault_root"]).resolve()),
                "binding_id": kwargs["binding_id"],
                "include_compatibility": bool(kwargs.get("include_compatibility", False)),
            }
        )
        receipt = dict(operations.drain_outbox(**kwargs))
        trace.setdefault("drain_receipts", []).append(receipt)
        return receipt

    return replace(
        operations,
        scan_markdown_files=scan,
        ingest_changed_payload=payload,
        drain_outbox=drain,
    )


def test_lifecycle_drain_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp

    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from app.events.types import INGEST_VAULT_CHANGED
    from app.instance import binding_removal
    from app.services.outbox import derive_idempotency_key
    from app.cli.watcher import observed_ingest_payload
    from app.watcher.vault_watcher import _scan_md_files
    from app.workers.outbox_worker import drain_binding_outbox

    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    forbidden_edges = (
        ("app.instance.binding_removal", "app.watcher.registry"),
        ("app.instance.binding_removal", "app.watcher.vault_watcher"),
        ("app.instance.binding_removal", "app.workers.outbox_worker"),
        ("app.instance.runtime", "app.workers.outbox_worker"),
    )
    for importer, imported in forbidden_edges:
        assert graph.get_import_details(importer=importer, imported=imported) == []

    fixture_root = tmp_path / "return-imports"
    fixture_app = fixture_root / "app"
    instance = fixture_app / "instance"
    nested = instance / "nested"
    watcher = fixture_app / "watcher"
    workers = fixture_app / "workers"
    for package in (fixture_app, instance, nested, watcher, workers):
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (watcher / "registry.py").write_text("", encoding="utf-8")
    (workers / "outbox_worker.py").write_text("", encoding="utf-8")
    (instance / "qualified.py").write_text(
        "import app.watcher.registry as registry\n", encoding="utf-8"
    )
    (instance / "fromlist.py").write_text(
        "from app.workers import outbox_worker\n", encoding="utf-8"
    )
    (nested / "relative.py").write_text(
        "from ...watcher import registry\n", encoding="utf-8"
    )
    # Build these `app.*` imports in a clean interpreter so Grimp resolves the
    # synthetic package root rather than this test process's already-loaded app.
    layer_probe = """
import json
import grimp
graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
modules = (
    "app.instance.qualified",
    "app.instance.fromlist",
    "app.instance.nested.relative",
)
print(json.dumps(sorted([
    [importer, imported]
    for importer in modules
    for imported in graph.find_modules_directly_imported_by(importer)
    if imported in {"app.watcher.registry", "app.workers.outbox_worker"}
])))
"""
    probe_env = dict(os.environ)
    probe_env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-c", layer_probe],
        cwd=fixture_root,
        env=probe_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    detected_edges = {tuple(row) for row in json.loads(result.stdout)}
    assert detected_edges == {
        ("app.instance.qualified", "app.watcher.registry"),
        ("app.instance.fromlist", "app.workers.outbox_worker"),
        ("app.instance.nested.relative", "app.watcher.registry"),
    }

    from scripts.package_registry import load_registry, violated_rule

    registry = load_registry()
    layer_violations = {
        (violated_rule(registry, importer, imported), importer, imported)
        for importer, imported in detected_edges
    }
    assert layer_violations == {
        (
            "memory-forward-only",
            "app.instance.qualified",
            "app.watcher.registry",
        ),
        (
            "memory-forward-only",
            "app.instance.fromlist",
            "app.workers.outbox_worker",
        ),
        (
            "memory-forward-only",
            "app.instance.nested.relative",
            "app.watcher.registry",
        ),
    }
    production = production_binding_lifecycle_operations()
    assert production.scan_markdown_files is _scan_md_files
    assert production.ingest_changed_payload.func is observed_ingest_payload().func
    assert production.ingest_changed_payload.keywords == observed_ingest_payload().keywords
    assert production.drain_outbox.func is drain_binding_outbox
    assert production.drain_outbox.keywords["handlers"].refresh_panel is not None

    from app.cli import cli as application_cli
    from app.instance.runtime import main as instance_runtime_main

    migrated_commands = (
        "binding-remove",
        "binding-reactivate",
        "binding-lifecycle-recover",
    )
    assert set(migrated_commands) <= set(application_cli.commands)
    for command in migrated_commands:
        with pytest.raises(SystemExit) as refusal:
            instance_runtime_main([command])
        assert refusal.value.code == 2

    from tests._mvr06b_handoff_harness import mvr06b_instance, stub_settings_reload

    runtime, _first, (second,) = mvr06b_instance(tmp_path / "reactivation", monkeypatch)
    stub_settings_reload(monkeypatch)
    binding_id = second.vault_binding_id
    root = Path(second.path)
    real_operations = production_binding_lifecycle_operations()
    runtime.remove(binding_id)
    stores: dict[str, _SyntheticDrainQueue] = {}
    traces: dict[str, dict[str, list[Any]]] = {}
    reactivation_ids = {
        "real": UUID("00000000-0000-0000-0000-000000000001"),
        "alternate": UUID("00000000-0000-0000-0000-000000000002"),
    }
    epochs: dict[str, int] = {}
    for name in ("real", "alternate"):
        if name == "alternate":
            runtime.remove(binding_id)
        store = _SyntheticDrainQueue()
        stores[name] = store
        active_queue: list[_SyntheticDrainQueue | None] = [store]
        provider = (
            real_operations
            if name == "real"
            else replace(
                real_operations,
                scan_markdown_files=_alternative_scan,
                ingest_changed_payload=_alternative_payload,
                drain_outbox=store.alternate_drain,
            )
        )
        trace: dict[str, list[Any]] = {
            "scanned_paths": [],
            "payloads": [],
            "drains": [],
            "drain_receipts": [],
        }
        traces[name] = trace
        runtime.binding_lifecycle_operations = _traced_operations(provider, trace)
        with monkeypatch.context() as scoped:
            _install_synthetic_outbox(scoped, active_queue)
            with scoped.context() as deterministic_id:
                deterministic_id.setattr(
                    binding_removal,
                    "uuid4",
                    lambda value=reactivation_ids[name]: value,
                )
                registration = runtime.reactivate_removed(root)
        epochs[name] = int(registration.extensions["contentEpoch"])

    assert traces["real"]["scanned_paths"] == traces["alternate"]["scanned_paths"]
    assert traces["real"]["payloads"] == traces["alternate"]["payloads"]
    assert len(traces["real"]["scanned_paths"]) == len(
        traces["alternate"]["scanned_paths"]
    ) == 1
    assert traces["real"]["drains"] == traces["alternate"]["drains"]
    assert traces["real"]["drains"][0]["binding_id"] == binding_id
    assert traces["real"]["drains"][0]["include_compatibility"] is False
    assert len(traces["real"]["drain_receipts"]) == len(
        traces["alternate"]["drain_receipts"]
    ) == 1

    normalized_rows: dict[str, list[tuple[str, str, str]]] = {}
    normalized_receipts: dict[str, list[tuple[str, str, str]]] = {}
    normalized_effects: dict[str, list[tuple[str, str, str]]] = {}
    for name in ("real", "alternate"):
        normalized_rows[name] = []
        store = stores[name]
        for row in store.rows.values():
            if row["producer"] != "shared.instance.binding_reactivation":
                continue
            payload = row["payload"]
            binding = str(row["vault_binding_id"])
            relative_path = str(payload["relative_path"])
            content_hash = str(payload["hash"])
            expected_key = derive_idempotency_key(
                INGEST_VAULT_CHANGED,
                binding_id,
                f"reactivation-{reactivation_ids[name]}:{epochs[name]}:{relative_path}:{content_hash}",
            )
            assert row["id"] == expected_key
            assert binding == binding_id
            normalized_rows[name].append((binding, relative_path, content_hash))
        receipt = traces[name]["drain_receipts"][0]
        assert receipt["source_binding_id"] == binding_id
        assert receipt["unsettled"] == 0
        normalized_receipts[name] = [
            (
                str(store.rows[row_id]["vault_binding_id"]),
                str(store.rows[row_id]["payload"]["relative_path"]),
                str(store.rows[row_id]["payload"]["hash"]),
            )
            for row_id in receipt["terminal_row_ids"]
        ]
        normalized_effects[name] = [
            (
                binding,
                str(store.rows[row_id]["payload"]["relative_path"]),
                str(store.rows[row_id]["payload"]["hash"]),
            )
            for row_id, binding, _provider_name in store.effects
        ]
    assert normalized_rows["real"] == normalized_rows["alternate"]
    assert normalized_receipts["real"] == normalized_receipts["alternate"]
    assert normalized_effects["real"] == normalized_effects["alternate"]
    assert all(row["phase"] == "terminal" for row in stores["real"].rows.values())
    assert all(row["phase"] == "terminal" for row in stores["alternate"].rows.values())

    from tests._mvr05c_transfer_harness import transfer_pair

    transfer_traces: dict[str, dict[str, list[Any]]] = {}
    transfer_stores: dict[str, _SyntheticDrainQueue] = {}
    transfer_compatibility: dict[str, bool] = {}
    for name in ("real", "alternate"):
        case_root = tmp_path / f"transfer-{name}"
        case_root.mkdir()
        source, destination, registration, stop_and_prove = transfer_pair(case_root, monkeypatch)
        store = _SyntheticDrainQueue()
        transfer_stores[name] = store
        store.seed("source-row", registration.vault_binding_id)
        store.seed("compatibility-row", "compatibility-binding")
        active_queue = [store]
        from app.instance.binding_ids import COMPATIBILITY_BINDING_ID

        compatibility_store = _SyntheticDrainQueue()
        compatibility_store.seed("compatibility-selected-row", COMPATIBILITY_BINDING_ID)
        if name == "real":
            with monkeypatch.context() as compatibility_scope:
                _install_synthetic_outbox(compatibility_scope, [compatibility_store])
                compatibility_receipt = real_operations.drain_outbox(
                    vault_root=Path(registration.path),
                    binding_id=registration.vault_binding_id,
                    include_compatibility=True,
                )
        else:
            compatibility_receipt = compatibility_store.alternate_drain(
                vault_root=Path(registration.path),
                binding_id=registration.vault_binding_id,
                include_compatibility=True,
            )
        assert compatibility_receipt["terminal_row_ids"] == ["compatibility-selected-row"]
        assert compatibility_store.effects == [
            (
                "compatibility-selected-row",
                COMPATIBILITY_BINDING_ID,
                "production-worker" if name == "real" else "alternate-provider",
            )
        ]
        provider = (
            real_operations
            if name == "real"
            else replace(
                real_operations,
                scan_markdown_files=_alternative_scan,
                ingest_changed_payload=_alternative_payload,
                drain_outbox=store.alternate_drain,
            )
        )
        drain_calls: list[dict[str, object]] = []
        trace = {"scanned_paths": [], "payloads": [], "drains": drain_calls, "drain_receipts": []}
        transfer_traces[name] = trace
        source.binding_lifecycle_operations = _traced_operations(provider, trace)
        with monkeypatch.context() as scoped:
            _install_synthetic_outbox(scoped, active_queue)
            source.transfer_to(destination, registration.vault_binding_id, stop_and_prove=stop_and_prove)
        intent = json.loads((source.layout.root / "channel-transfer.json").read_text())
        transfer_compatibility[name] = bool(intent["compatibility_source"])
        assert len(drain_calls) == 2
        assert [call["binding_id"] for call in drain_calls] == [
            registration.vault_binding_id,
            registration.vault_binding_id,
        ]
        assert [call["include_compatibility"] for call in drain_calls] == [
            transfer_compatibility[name],
            transfer_compatibility[name],
        ]
        assert intent["drain_receipt"]["source_binding_id"] == registration.vault_binding_id
        assert intent["final_drain_receipt"]["source_binding_id"] == registration.vault_binding_id
        assert intent["drain_receipt"] == trace["drain_receipts"][0]
        assert intent["final_drain_receipt"] == trace["drain_receipts"][1]
        assert "source-row" in intent["drain_receipt"]["terminal_row_ids"]
        assert "compatibility-row" not in intent["drain_receipt"]["terminal_row_ids"]
        assert store.rows["compatibility-row"]["phase"] == "pending"
    assert transfer_compatibility["real"] == transfer_compatibility["alternate"]
    normalize_transfer_receipts = lambda name: [
        {
            **receipt,
            "source_binding_id": "same-source-binding",
        }
        for receipt in transfer_traces[name]["drain_receipts"]
    ]
    assert normalize_transfer_receipts("real") == normalize_transfer_receipts("alternate")
    for name, provider in (("real", "production-worker"), ("alternate", "alternate-provider")):
        assert [row[0] for row in transfer_stores[name].effects] == ["source-row"]
        assert [row[2] for row in transfer_stores[name].effects] == [provider]



class _SyntheticLifecycleQueue:
    """File-backed claim receipt sink that survives a fresh runtime/provider process."""

    def __init__(self, mode: str, state_path: Path) -> None:
        self.mode = mode
        self.state_path = state_path
        if self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        else:
            state = {
                "rows": {},
                "write_attempts": [],
                "effects": [],
                "drain_calls": 0,
                "injected": False,
            }
        self.rows: dict[str, dict[str, Any]] = state["rows"]
        self.write_attempts: list[str] = state["write_attempts"]
        self.effects: list[str] = state["effects"]
        self.drain_calls = int(state["drain_calls"])
        self.injected = bool(state["injected"])
        self._persist()

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "rows": self.rows,
                    "write_attempts": self.write_attempts,
                    "effects": self.effects,
                    "drain_calls": self.drain_calls,
                    "injected": self.injected,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def write(
        self,
        event: Any,
        *,
        idempotency_key: str,
        vault_binding_id: str | None,
        producer: str | None,
        **_kwargs: Any,
    ) -> str:
        if not idempotency_key or not vault_binding_id:
            raise AssertionError("synthetic queue requires stable lifecycle identity")
        self.write_attempts.append(idempotency_key)
        self.rows.setdefault(
            idempotency_key,
            {
                "id": idempotency_key,
                "binding_id": vault_binding_id,
                "payload": dict(event.payload),
                "producer": producer,
                "phase": "pending",
            },
        )
        self._persist()
        return idempotency_key

    def _apply_effect_and_receipt(self, row: dict[str, Any], phase: str) -> None:
        # This is an append-only effect log: a second invocation is recorded again
        # and the test fails. Receipt state, not provider process memory, prevents replay.
        self.effects.append(str(row["id"]))
        row["phase"] = phase
        self._persist()

    def drain(
        self, *, vault_root: Path, binding_id: str, include_compatibility: bool = False
    ) -> dict[str, Any]:
        del vault_root
        self.drain_calls += 1
        self._persist()
        if include_compatibility:
            raise AssertionError("reactivation drain must remain binding scoped")
        rows = [
            row
            for row in sorted(self.rows.values(), key=lambda item: str(item["id"]))
            if row["binding_id"] == binding_id and row["phase"] != "terminal"
        ]
        if not self.injected and rows:
            self.injected = True
            first = rows[0]
            if self.mode == "claimed-timeout":
                first["phase"] = "claimed"
                self._persist()
                raise TimeoutError("synthetic claim holder timed out before effect")
            if self.mode == "effect-outcome-timeout":
                self._apply_effect_and_receipt(first, "effect_outcome_durable")
                raise TimeoutError("synthetic reply lost after durable effect receipt")
            if self.mode == "indeterminate":
                self._apply_effect_and_receipt(first, "effect_reconciliation_required")
                raise RuntimeError("synthetic effect outcome is indeterminate")
            raise AssertionError(f"unknown synthetic failure mode: {self.mode}")

        uncertain = [row for row in rows if row["phase"] == "effect_reconciliation_required"]
        if uncertain:
            raise RuntimeError("synthetic drain remains reconciliation-required")

        terminal: list[str] = []
        for row in rows:
            if row["phase"] in {"pending", "claimed"}:
                self._apply_effect_and_receipt(row, "effect_outcome_durable")
            if row["phase"] != "effect_outcome_durable":
                raise AssertionError(f"cannot acknowledge synthetic row in {row['phase']}")
            row["phase"] = "terminal"
            terminal.append(str(row["id"]))
            self._persist()
        return {
            "schema": "binding-transfer-drain.v1",
            "source_binding_id": binding_id,
            "terminal_row_ids": terminal,
            "unsettled": 0,
        }

    def reconcile_indeterminate(self) -> None:
        for row in self.rows.values():
            if row["phase"] == "effect_reconciliation_required":
                # Test authority supplies the exact durable outcome; the provider
                # resumes receipt acknowledgement without applying the effect again.
                row["phase"] = "effect_outcome_durable"
        self._persist()


def test_lifecycle_drain_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from tests._mvr_default_vault_harness import reopen_runtime
    from tests._mvr06b_handoff_harness import mvr06b_instance, stub_settings_reload

    runtime, _first, (second,) = mvr06b_instance(tmp_path, monkeypatch)
    stub_settings_reload(monkeypatch)
    binding_id = second.vault_binding_id
    root = Path(second.path)
    runtime.remove(binding_id)
    before_registry = runtime.registry.load()
    before_ledger = runtime.ledger.load()
    runtime.binding_lifecycle_operations = None

    with pytest.raises(CapabilityNotReadyError, match="operations are not configured"):
        runtime.reactivate_removed(root)
    assert runtime.registry.load() == before_registry
    assert runtime.ledger.load() == before_ledger
    assert not (runtime.layout.root / "binding-reactivation.json").exists()

    production = production_binding_lifecycle_operations()

    def fail_scan(_root: Path) -> dict[str, float]:
        raise OSError("synthetic scan outage")

    runtime.binding_lifecycle_operations = replace(
        production,
        scan_markdown_files=fail_scan,
        ingest_changed_payload=production.ingest_changed_payload,
        drain_outbox=production.drain_outbox,
    )
    with pytest.raises(OSError, match="synthetic scan outage"):
        runtime.reactivate_removed(root)
    registration = runtime.registry.load().registrations[binding_id]
    assert registration.extensions.get("lifecycleState") == "reactivating"
    intent = json.loads((runtime.layout.root / "binding-reactivation.json").read_text())
    assert intent["phase"] == "derived_invalidated"

    restarted_runtime = reopen_runtime(runtime, tmp_path, channel=runtime.layout.channel_id)
    restarted_runtime.binding_lifecycle_operations = production
    recovered = restarted_runtime.recover_reactivation()
    assert recovered is not None
    assert recovered.vault_binding_id == binding_id
    assert recovered.extensions.get("lifecycleState") is None
    assert restarted_runtime.recover_reactivation() is None


@pytest.mark.parametrize(
    "mode,first_error",
    (
        ("claimed-timeout", TimeoutError),
        ("effect-outcome-timeout", TimeoutError),
        ("indeterminate", RuntimeError),
    ),
)
def test_lifecycle_drain_partial_claim_timeout_and_indeterminate_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    first_error: type[Exception],
) -> None:
    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from app.services import outbox as outbox_service
    from tests._mvr_default_vault_harness import reopen_runtime
    from tests._mvr06b_handoff_harness import mvr06b_instance, stub_settings_reload

    runtime, _first, (second,) = mvr06b_instance(tmp_path, monkeypatch)
    stub_settings_reload(monkeypatch)
    binding_id = second.vault_binding_id
    root = Path(second.path)
    note = root / "uncertain-drain.md"
    note.write_text("synthetic lifecycle drain source\n", encoding="utf-8")
    runtime.remove(binding_id)

    real = production_binding_lifecycle_operations()
    state_path = tmp_path / "synthetic-outbox-state.json"
    queue = _SyntheticLifecycleQueue(mode, state_path)

    def install_provider(
        candidate: Any, provider_queue: _SyntheticLifecycleQueue
    ) -> None:
        candidate.binding_lifecycle_operations = replace(
            real,
            scan_markdown_files=real.scan_markdown_files,
            ingest_changed_payload=real.ingest_changed_payload,
            drain_outbox=provider_queue.drain,
        )

    install_provider(runtime, queue)
    monkeypatch.setattr(outbox_service, "write_outbox_event", queue.write)
    with pytest.raises(first_error):
        runtime.reactivate_removed(root)

    journal_path = runtime.layout.root / "binding-reactivation.json"
    registration = runtime.registry.load().registrations[binding_id]
    assert registration.extensions.get("lifecycleState") == "reactivating"
    assert json.loads(journal_path.read_text(encoding="utf-8"))["phase"] == "derived_invalidated"

    restarted_runtime = reopen_runtime(runtime, tmp_path, channel=runtime.layout.channel_id)
    restarted_queue = _SyntheticLifecycleQueue(mode, state_path)
    install_provider(restarted_runtime, restarted_queue)
    monkeypatch.setattr(outbox_service, "write_outbox_event", restarted_queue.write)

    if mode == "indeterminate":
        with pytest.raises(RuntimeError, match="reconciliation-required"):
            restarted_runtime.recover_reactivation()
        assert restarted_runtime.registry.load().registrations[binding_id].extensions.get(
            "lifecycleState"
        ) == "reactivating"
        assert json.loads(journal_path.read_text(encoding="utf-8"))["phase"] == "derived_invalidated"
        assert len(restarted_queue.effects) == 1
        restarted_queue.reconcile_indeterminate()

        # Reconciliation itself is durable; the next process resumes only receipt
        # acknowledgement and cannot call the already completed external effect again.
        restarted_runtime = reopen_runtime(
            restarted_runtime, tmp_path, channel=runtime.layout.channel_id
        )
        restarted_queue = _SyntheticLifecycleQueue(mode, state_path)
        install_provider(restarted_runtime, restarted_queue)
        monkeypatch.setattr(outbox_service, "write_outbox_event", restarted_queue.write)

    recovered = restarted_runtime.recover_reactivation()
    assert recovered is not None and recovered.vault_binding_id == binding_id
    assert recovered.extensions.get("lifecycleState") is None
    assert restarted_runtime.recover_reactivation() is None
    assert json.loads(journal_path.read_text(encoding="utf-8"))["phase"] == "complete"

    row_ids = set(restarted_queue.rows)
    assert row_ids
    assert set(restarted_queue.effects) == row_ids
    assert len(restarted_queue.effects) == len(row_ids), "a completed effect was invoked again"
    assert set(restarted_queue.write_attempts) == row_ids, "restart changed a durable idempotency key"
    assert all(row["phase"] == "terminal" for row in restarted_queue.rows.values())
    assert restarted_queue.drain_calls == (3 if mode == "indeterminate" else 2)
