"""The write policy can be exercised without importing health diagnostics."""

from __future__ import annotations

import collections
import subprocess
import sys
from pathlib import Path

import pytest

from app.health_contract import DEFAULT_CONTRACT
from app.health_snapshot import WRITE_BLOCKED_STATES
from app.vault.manager import VaultManager
from app.write_guard import (
    DEFAULT_BOOTSTRAP_ACTIONS,
    DEFAULT_WRITE_GUARD,
    WriteGuard,
    WritesBlockedError,
)
from app.write_guard_policy import WriteGuardPolicy, WritesBlockedError as PolicyError
from scripts.package_registry import _grimp_import_data

ROOT = Path(__file__).resolve().parents[2]


def _return_path(edges: list[dict], start: str, targets: set[str]) -> list[str] | None:
    adjacency: dict[str, list[str]] = collections.defaultdict(list)
    for edge in edges:
        adjacency[edge["importer"]].append(edge["imported"])
    queue = collections.deque([[start]])
    seen = {start}
    while queue:
        path = queue.popleft()
        if path[-1] in targets:
            return path
        for neighbor in adjacency[path[-1]]:
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append([*path, neighbor])
    return None


def test_guard_provider_substitution_and_import_direction(tmp_path, monkeypatch):
    graph = _grimp_import_data(ROOT)
    forbidden = {"app.health_contract", "app.write_guard"}
    assert _return_path(graph["edges"], "app.write_guard_policy", forbidden) is None
    assert _return_path(graph["edges"], "app.health_snapshot", forbidden) is None

    # Exercise the same graph scanner with a local reverse import hidden behind
    # a top-level module; a package-only SCC check would miss this path.
    package = tmp_path / "app"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "write_guard_policy.py").write_text("from app.health_snapshot import value\n")
    (package / "health_snapshot.py").write_text(
        "value = 1\ndef reverse():\n    import app.bridge\n"
    )
    (package / "bridge.py").write_text("def reverse():\n    import app.health_contract\n")
    (package / "health_contract.py").write_text("")
    injected = _grimp_import_data(tmp_path)
    assert _return_path(injected["edges"], "app.write_guard_policy", forbidden) == [
        "app.write_guard_policy",
        "app.health_snapshot",
        "app.bridge",
        "app.health_contract",
    ]

    assert WritesBlockedError is PolicyError
    assert WRITE_BLOCKED_STATES == {"safe_mode", "unhealthy"}
    assert DEFAULT_WRITE_GUARD.snapshot_fn.__self__ is DEFAULT_CONTRACT
    assert WriteGuard().snapshot_fn.__self__ is DEFAULT_CONTRACT
    calls = []

    def provider(state):
        def snapshot():
            calls.append(state)
            return {"state": state, "reason": "synthetic"}

        return snapshot

    # Same production Vault consumer, with only the provider changed.
    for state in ("running", "safe_mode"):
        manager = VaultManager(write_guard=WriteGuardPolicy(provider(state)))
        effects = []
        monkeypatch.setattr(
            manager.markdown_store,
            "write_frontmatter",
            lambda *args, **kwargs: effects.append((args, kwargs)),
        )
        if state == "safe_mode":
            with pytest.raises(WritesBlockedError) as exc:
                manager._ensure_frontmatter_id(
                    tmp_path / "vault.md", {}, key="vaultId", prefix="v", body="synthetic"
                )
            assert (exc.value.state, exc.value.reason, exc.value.action) == (
                state,
                "synthetic",
                "vault.identity_heal",
            )
            assert effects == []
        else:
            assert manager._ensure_frontmatter_id(
                tmp_path / "vault.md", {}, key="vaultId", prefix="v", body="synthetic"
            ).startswith("v-")
            assert len(effects) == 1
    assert calls == ["running", "safe_mode"]

    class FalseProvider:
        def __bool__(self):
            return False

        def __call__(self):
            return {"state": "unhealthy", "reason": "false provider"}

    false_provider = FalseProvider()
    assert WriteGuard(false_provider).snapshot_fn is false_provider
    with pytest.raises(WritesBlockedError, match="false provider"):
        WriteGuard(false_provider).assert_writes_allowed("normal.write")

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; "
            "from app.vault.manager import VaultManager; "
            "from app.write_guard_policy import WriteGuardPolicy; "
            "manager = VaultManager(write_guard=WriteGuardPolicy(lambda: {'state': 'running'})); "
            "manager.validate_vault(Path(sys.argv[1])); "
            "assert 'app.health_contract' not in sys.modules",
            str(tmp_path / "missing-vault"),
        ],
        cwd=ROOT,
        check=True,
    )

    # A cold policy import must not initialize concrete diagnostics. The public
    # composition must also work in either import order.
    for first in ("app.write_guard_policy", "app.vault.manager", "app.health_contract"):
        subprocess.run(
            [
                sys.executable,
                "-c",
                f"import sys; import {first}; "
                + (
                    "assert 'app.health_contract' not in sys.modules; "
                    if first.endswith("policy")
                    else ""
                )
                + "from app.write_guard import WriteGuard; assert WriteGuard().snapshot_fn",
            ],
            cwd=ROOT,
            check=True,
        )


def test_production_write_refusal_and_bootstrap_limits(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.api.app import app
    from app.api.routes import ingest

    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    effects = []
    monkeypatch.setattr(
        ingest, "insert_object_and_outbox", lambda *a, **kw: effects.append((a, kw))
    )
    body = {
        "uuid": "00000000-0000-0000-0000-0000000004d4",
        "title": "Synthetic",
        "review_state": "inbox",
        "content": "body",
    }
    client = TestClient(app, raise_server_exceptions=False)

    # Exercise the real default evaluator binding through the production route.
    for state in ("safe_mode", "unhealthy", "running", "degraded"):
        monkeypatch.setattr(
            DEFAULT_CONTRACT,
            "_evaluate",
            lambda state=state: {"state": state, "reason": "synthetic"},
        )
        effects.clear()
        response = client.post("/ingest", json=body)
        if state in WRITE_BLOCKED_STATES:
            assert response.status_code == 409
            detail = response.json()["detail"]
            assert detail["reason"] == "synthetic"
            assert state in detail["message"] and ingest._WRITE_GUARD_ACTION in detail["message"]
            assert effects == []
        else:
            assert response.status_code == 200
            assert len(effects) == 1

    def broken():
        raise ValueError("synthetic evaluation failure")

    monkeypatch.setattr(DEFAULT_CONTRACT, "_evaluate", broken)
    effects.clear()
    assert client.post("/ingest", json=body).status_code == 500
    assert effects == []
    with pytest.raises(ValueError, match="synthetic evaluation failure"):
        WriteGuard().assert_writes_allowed("normal.write")

    assert DEFAULT_BOOTSTRAP_ACTIONS == {
        "yggdrasil.scaffold",
        "vault.layout_ensure",
        "product.source_backed_rebuild",
    }
    guard = WriteGuard(broken)
    for action in DEFAULT_BOOTSTRAP_ACTIONS:
        guard.assert_writes_allowed(action)
        with pytest.raises(ValueError):
            WriteGuard(broken, bootstrap_actions=()).assert_writes_allowed(action)
    for action in (
        "normal.write",
        "yggdrasil.scaffold.extra",
        "vault.layout_ensure2",
        "product.source_backed_rebuild.extra",
    ):
        with pytest.raises(ValueError):
            guard.assert_writes_allowed(action)
    with pytest.raises(ValueError):
        WriteGuard(broken, bootstrap_actions=("yggdrasil.scaffold.extra",)).assert_writes_allowed(
            "yggdrasil.scaffold.extra"
        )
    restricted = WriteGuard(
        lambda: {"state": "unhealthy", "reason": "restricted"},
        bootstrap_actions=("vault.layout_ensure",),
    )
    restricted.assert_writes_allowed("vault.layout_ensure")
    with pytest.raises(WritesBlockedError) as exc:
        restricted.assert_writes_allowed("yggdrasil.scaffold")
    assert (exc.value.state, exc.value.reason, exc.value.action) == (
        "unhealthy",
        "restricted",
        "yggdrasil.scaffold",
    )

    # Default Vault construction uses the same real guard, and a failed
    # evaluation cannot reach the filesystem writer.
    manager = VaultManager()
    assert manager._write_guard is DEFAULT_WRITE_GUARD
    vault_effects = []
    monkeypatch.setattr(
        manager.markdown_store, "write_frontmatter", lambda *a, **kw: vault_effects.append((a, kw))
    )
    with pytest.raises(ValueError, match="synthetic evaluation failure"):
        manager._ensure_frontmatter_id(
            tmp_path / "vault.md", {}, key="vaultId", prefix="v", body="synthetic"
        )
    assert vault_effects == []
