"""#6872: event schemas stay independent from delivery implementations."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
EVENTS_ROOT = ROOT / "app" / "events"


def _import_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_schema_does_not_import_delivery() -> None:
    """The schema package is a contract foundation, never a delivery consumer."""

    schema_modules = _import_modules(EVENTS_ROOT / "schema.py")
    assert not any(
        module == "app.outbox" or module.startswith("app.outbox.")
        or module == "app.services.outbox" or module.startswith("app.services.outbox_")
        or module.startswith("app.workers")
        for module in schema_modules
    ), sorted(schema_modules)

    # Other event-contract modules follow the same one-way rule. The historical
    # outbox.py entrypoint is the sole compatibility shim and is checked below.
    for path in sorted(EVENTS_ROOT.glob("*.py")):
        if path.name in {"__init__.py", "outbox.py"}:
            continue
        imports = _import_modules(path)
        assert not any(
            module == "app.outbox" or module.startswith("app.outbox.")
            or module == "app.services.outbox" or module.startswith("app.services.outbox_")
            or module.startswith("app.workers")
            for module in imports
        ), f"{path.relative_to(ROOT)} imports delivery: {sorted(imports)}"

    shim_tree = ast.parse((EVENTS_ROOT / "outbox.py").read_text(encoding="utf-8"))
    functions = [
        node.name
        for node in ast.walk(shim_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    assert functions == ["__getattr__"], (
        "app.events.outbox must remain a lazy compatibility export, not a second implementation"
    )

    for relative in (
        "app/outbox/durable.py",
        "app/outbox/claims.py",
        "app/outbox/diagnostics.py",
        "app/outbox/events.py",
    ):
        assert (ROOT / relative).exists(), relative
