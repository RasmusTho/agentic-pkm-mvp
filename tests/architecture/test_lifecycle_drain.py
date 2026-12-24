"""Binding recovery injects execution effects at its real composition boundary."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from app.instance.runtime import BindingLifecycleOperations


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
        return dict(operations.drain_outbox(**kwargs))

    return BindingLifecycleOperations(
        scan_markdown_files=scan,
        ingest_changed_payload=payload,
        drain_outbox=drain,
    )


def test_lifecycle_drain_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp

    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from app.events.types import INGEST_VAULT_CHANGED
    from app.instance import binding_removal
    from app.services import outbox as outbox_service
    from app.services.outbox import derive_idempotency_key
    from app.watcher.registry import ingest_vault_changed_payload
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
    fixture = fixture_root / "lifecycle_return_probe"
    (fixture / "nested").mkdir(parents=True)
    (fixture / "__init__.py").write_text("", encoding="utf-8")
    (fixture / "nested" / "__init__.py").write_text("", encoding="utf-8")
    (fixture / "consumer.py").write_text("", encoding="utf-8")
    (fixture / "qualified.py").write_text(
        "import lifecycle_return_probe.consumer as consumer\n", encoding="utf-8"
    )
    (fixture / "fromlist.py").write_text(
        "from lifecycle_return_probe import consumer\n", encoding="utf-8"
    )
    (fixture / "nested" / "relative.py").write_text(
        "from .. import consumer\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(fixture_root))
    injected = grimp.build_graph("lifecycle_return_probe", cache_dir=None)
    for importer in (
        "lifecycle_return_probe.qualified",
        "lifecycle_return_probe.fromlist",
        "lifecycle_return_probe.nested.relative",
    ):
        assert injected.get_import_details(
            importer=importer, imported="lifecycle_return_probe.consumer"
        ), f"Grimp missed injected return import from {importer}"

    production = production_binding_lifecycle_operations()
    assert production.scan_markdown_files is _scan_md_files
    assert production.ingest_changed_payload is ingest_vault_changed_payload
    assert production.drain_outbox is drain_binding_outbox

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
    alternate_drain_calls: list[dict[str, object]] = []

    def alternate_drain(
        *, vault_root: Path, binding_id: str, include_compatibility: bool = False
    ) -> dict[str, Any]:
        alternate_drain_calls.append(
            {
                "vault_root": str(Path(vault_root).resolve()),
                "binding_id": binding_id,
                "include_compatibility": include_compatibility,
            }
        )
        return real_operations.drain_outbox(
            vault_root=Path(vault_root).resolve(),
            binding_id=str(binding_id),
            include_compatibility=bool(include_compatibility),
        )

    alternate_operations = BindingLifecycleOperations(
        scan_markdown_files=_alternative_scan,
        ingest_changed_payload=_alternative_payload,
        drain_outbox=alternate_drain,
    )
    captured: dict[str, list[dict[str, object]]] = {"real": [], "alternate": []}
    active: list[str | None] = [None]
    actual_write = outbox_service.write_outbox_event

    def capture_write(event: Any, *args: Any, **kwargs: Any) -> Any:
        name = active[0]
        if name is not None and kwargs.get("producer") == "shared.instance.binding_reactivation":
            captured[name].append(
                {
                    "key": kwargs["idempotency_key"],
                    "binding_id": kwargs["vault_binding_id"],
                    "payload": dict(event.payload),
                }
            )
        return actual_write(event, *args, **kwargs)

    monkeypatch.setattr(outbox_service, "write_outbox_event", capture_write)
    traces: dict[str, dict[str, list[Any]]] = {}
    reactivation_ids = {
        "real": UUID("00000000-0000-0000-0000-000000000001"),
        "alternate": UUID("00000000-0000-0000-0000-000000000002"),
    }
    epochs: dict[str, int] = {}
    runtime.remove(binding_id)
    for name, provider in (("real", real_operations), ("alternate", alternate_operations)):
        if name == "alternate":
            runtime.remove(binding_id)
        trace: dict[str, list[Any]] = {"scanned_paths": [], "payloads": [], "drains": []}
        traces[name] = trace
        runtime.binding_lifecycle_operations = _traced_operations(provider, trace)
        active[0] = name
        with monkeypatch.context() as scoped:
            scoped.setattr(binding_removal, "uuid4", lambda value=reactivation_ids[name]: value)
            registration = runtime.reactivate_removed(root)
        active[0] = None
        epochs[name] = int(registration.extensions["contentEpoch"])

    assert traces["real"]["scanned_paths"] == traces["alternate"]["scanned_paths"]
    assert traces["real"]["payloads"] == traces["alternate"]["payloads"]
    assert len(traces["real"]["scanned_paths"]) == len(traces["alternate"]["scanned_paths"]) == 1
    assert traces["real"]["drains"] == traces["alternate"]["drains"]
    assert traces["real"]["drains"][0]["binding_id"] == binding_id
    assert traces["real"]["drains"][0]["include_compatibility"] is False
    assert len(captured["real"]) == len(captured["alternate"]) == len(
        traces["real"]["scanned_paths"][0]
    )

    normalized_rows: dict[str, list[tuple[str, str, str]]] = {}
    for name in ("real", "alternate"):
        normalized_rows[name] = []
        for row in captured[name]:
            payload = row["payload"]
            binding = str(row["binding_id"])
            relative_path = str(payload["relative_path"])
            content_hash = str(payload["hash"])
            expected_key = derive_idempotency_key(
                INGEST_VAULT_CHANGED,
                binding_id,
                f"reactivation-{reactivation_ids[name]}:{epochs[name]}:{relative_path}:{content_hash}",
            )
            assert row["key"] == expected_key
            assert binding == binding_id
            normalized_rows[name].append((binding, relative_path, content_hash))
    assert normalized_rows["real"] == normalized_rows["alternate"]

    from tests._mvr05c_transfer_harness import transfer_pair

    transfer_traces: dict[str, dict[str, list[Any]]] = {}
    transfer_compatibility: dict[str, bool] = {}
    for name, use_alternate in (("real", False), ("alternate", True)):
        case_root = tmp_path / f"transfer-{name}"
        case_root.mkdir()
        source, destination, registration, stop_and_prove = transfer_pair(case_root, monkeypatch)
        real_provider = production_binding_lifecycle_operations()
        drain_calls: list[dict[str, object]] = []
        if use_alternate:
            provider = BindingLifecycleOperations(
                scan_markdown_files=_alternative_scan,
                ingest_changed_payload=_alternative_payload,
                drain_outbox=lambda **kwargs: real_provider.drain_outbox(
                    vault_root=Path(kwargs["vault_root"]).resolve(),
                    binding_id=str(kwargs["binding_id"]),
                    include_compatibility=bool(kwargs.get("include_compatibility", False)),
                ),
            )
        else:
            provider = real_provider
        trace = {"scanned_paths": [], "payloads": [], "drains": drain_calls}
        transfer_traces[name] = trace
        source.binding_lifecycle_operations = _traced_operations(provider, trace)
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
    assert transfer_compatibility["real"] == transfer_compatibility["alternate"]
    assert len(transfer_traces["real"]["drains"]) == len(
        transfer_traces["alternate"]["drains"]
    ) == 2


def test_lifecycle_drain_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.cli.binding_lifecycle import production_binding_lifecycle_operations
    from app.instance.vault_registry import CapabilityNotReadyError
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

    runtime.binding_lifecycle_operations = BindingLifecycleOperations(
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

    runtime.binding_lifecycle_operations = production
    recovered = runtime.recover_reactivation()
    assert recovered is not None
    assert recovered.vault_binding_id == binding_id
    assert recovered.extensions.get("lifecycleState") is None
    assert runtime.recover_reactivation() is None
