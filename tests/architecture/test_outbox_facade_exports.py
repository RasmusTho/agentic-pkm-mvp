from __future__ import annotations

import ast
import importlib
from pathlib import Path


FACADE_SPECS = (
    ("app.services.outbox", "app.outbox.durable"),
    ("app.services.outbox_claims", "app.outbox.claims"),
    ("app.services.outbox_producers", "app.outbox.producers"),
)

OUTBOX_DELEGATING_EXPORTS = {
    "append_jsonl_outbox_event",
    "append_jsonl_record",
    "bootstrap",
    "count_deferred_outbox_rows",
    "count_outbox_events",
    "insert_object_and_outbox",
    "iter_jsonl_outbox_records",
    "loads_json_without_duplicate_keys",
    "open_outbox_txn_conn",
    "pending_transfer_rows",
    "read_jsonl_outbox_records",
    "self_owned_write_would_skip",
    "write_outbox_event",
}

OUTBOX_NON_ALL_COMPATIBILITY_EXPORTS = {
    "conn_rw",
    "ensure_schema",
    "is_registered_topic",
    "resolve_scalar_binding_runtime",
}


def _facade_path(module_name: str) -> Path:
    return Path(*module_name.split(".")).with_suffix(".py")


def _assert_no_wildcard_imports(module_name: str) -> None:
    tree = ast.parse(_facade_path(module_name).read_text(), filename=module_name)
    wildcard_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and any(alias.name == "*" for alias in node.names)
    ]
    assert not wildcard_imports, f"{module_name} must use explicit compatibility imports"


def test_legacy_outbox_exports_are_explicit_and_complete() -> None:
    for facade_name, owner_name in FACADE_SPECS:
        _assert_no_wildcard_imports(facade_name)
        facade = importlib.import_module(facade_name)
        owner = importlib.import_module(owner_name)

        assert facade.__all__ == owner.__all__
        for name in owner.__all__:
            assert hasattr(facade, name), f"{facade_name}.{name} is missing"
            if facade_name == "app.services.outbox" and name in OUTBOX_DELEGATING_EXPORTS:
                assert callable(getattr(facade, name))
            else:
                assert getattr(facade, name) is getattr(owner, name)

    facade = importlib.import_module("app.services.outbox")
    owner = importlib.import_module("app.outbox.durable")
    for name in OUTBOX_NON_ALL_COMPATIBILITY_EXPORTS:
        assert getattr(facade, name) is getattr(owner, name)
