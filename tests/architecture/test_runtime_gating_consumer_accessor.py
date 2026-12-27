"""Architecture guard for YouTube runtime-gating consumers (YSS-06/YSS-10)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.not_pg


def test_yss06_yss10_consume_gating_only_via_accessor() -> None:
    root = Path(__file__).resolve().parents[2]
    # The watcher composes the feature operation; the feature runtime reads the gates.
    runtime = root / "app/knowledge_acquisition/sync_runtime.py"
    tree = ast.parse(runtime.read_text(encoding="utf-8"), filename=str(runtime))
    tick = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "run_scheduled_sync_tick"
    )
    gate_calls = [
        node
        for node in ast.walk(tick)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_closed_gate_reason"
    ]
    assert len(gate_calls) == 1, runtime
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "resolve_accepted_runtime_gating"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "vault_context"
        for arg in gate_calls[0].args
        for node in ast.walk(arg)
    ), runtime
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "resolve"
        and any(
            isinstance(arg, ast.Name) and arg.id in {"context", "vault_context"}
            for arg in node.args
        )
        for node in ast.walk(tree)
    ), runtime

    for path in (
        root / "app/knowledge_acquisition/sync_scheduler.py",
        root / "app/cli/youtube_sync.py",
    ):
        if not path.exists():
            continue
        source = path.read_text(encoding="utf-8")
        if "youtubeSync.enabled" in source or "youtubeSync.runnerEnabled" in source:
            assert "resolve_accepted_runtime_gating" in source, path
            assert ".resolve(context)" not in source, path
