"""Database inputs remain replaceable without reversing ownership boundaries."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from psycopg.rows import dict_row

from app.config.database import (
    DEFAULT_DATABASE_DSN,
    RUNTIME_DATABASE_ENV_KEYS,
    DatabaseUrlError,
    resolve_database_url,
)
from app.config.locations import canonical_settings_root, resolve_settings_file
from app.db import db, dsn
from app.domain.binding_ids import COMPATIBILITY_BINDING_ID

ROOT = Path(__file__).resolve().parents[2]


def _forbidden_imports(source: str, forbidden: tuple[str, ...]) -> set[str]:
    """Inspect imports at every scope, including imports through import functions."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.append(node.module)
                if node.module == "app":
                    modules.extend(f"app.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            function = node.func
            name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
            if name in {"import_module", "__import__"} and isinstance(node.args[0], ast.Constant):
                if isinstance(node.args[0].value, str):
                    modules.append(node.args[0].value)
        found.update(
            module for module in modules
            if any(module == prefix or module.startswith(prefix + ".") for prefix in forbidden)
        )
    return found


def _clear_database_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (*RUNTIME_DATABASE_ENV_KEYS, "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PKM_ENVIRONMENT", "test")


def test_database_inputs_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.instance.binding_ids import COMPATIBILITY_BINDING_ID as legacy_binding
    from app.settings.locations import resolve_settings_file as legacy_resolver

    for relative, forbidden in (
        ("app/config/paths.py", ("app.settings",)),
        ("app/config/locations.py", ("app.settings",)),
        ("app/db/db.py", ("app.settings", "app.instance")),
        ("app/db/dsn.py", ("app.settings", "app.instance")),
        ("app/domain/binding_ids.py", ("app.settings", "app.instance", "app.db")),
    ):
        assert not _forbidden_imports((ROOT / relative).read_text(), forbidden), relative

    # Import the real consumers with the old owners unavailable.
    subprocess.run(
        [
            sys.executable, "-c",
            "import sys; "
            "import app.config.paths, app.db.db; "
            "assert 'app.settings' not in sys.modules; "
            "assert 'app.instance.binding_ids' not in sys.modules",
        ],
        cwd=ROOT, check=True,
    )
    assert legacy_binding == COMPATIBILITY_BINDING_ID == db.FILE_STATE_COMPATIBILITY_BINDING_ID
    assert legacy_resolver is resolve_settings_file

    vault = tmp_path / "vault"
    legacy = vault / "@Settings" / "watchers.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy", encoding="utf-8")
    assert resolve_settings_file(vault, "watchers.md", legacy_paths=(Path("@Settings/watchers.md"),)) == legacy
    canonical = canonical_settings_root(vault) / "watchers.md"
    canonical.parent.mkdir()
    canonical.write_text("canonical", encoding="utf-8")
    assert resolve_settings_file(vault, "watchers.md", legacy_paths=(Path("@Settings/watchers.md"),)) == canonical

    _clear_database_env(monkeypatch)
    assert dsn.resolve_dsn() == ""
    assert resolve_database_url({}, default=False) == ""
    assert dsn.resolve_runtime_dsn().endswith("/app_test")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://runtime:5432/runtime_test")
    assert dsn.resolve_runtime_dsn() == "postgresql://runtime:5432/runtime_test"
    assert dsn.resolve_runtime_dsn("postgresql+psycopg://explicit:5432/explicit_test") == (
        "postgresql://explicit:5432/explicit_test"
    )
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.setattr(dsn, "resolve_runtime_database_url", lambda _: "")
    assert dsn.resolve_runtime_dsn() == DEFAULT_DATABASE_DSN.replace("postgresql+psycopg://", "postgresql://", 1)

    # Replace the actual connection provider twice while keeping conn_ro/conn_rw unchanged.
    calls: list[tuple[str, tuple, dict]] = []
    def provider(name: str):
        def connect(*args, **kwargs):
            calls.append((name, args, kwargs))
            return name
        return connect

    monkeypatch.setattr(db, "_SCHEMA_INITIALIZED", True)
    for name in ("first", "replacement"):
        monkeypatch.setattr(db, "_connect", provider(name))
        assert db.conn_ro(conninfo="postgresql+psycopg://explicit:5432/explicit_test") == name
        assert db.conn_rw(conninfo="postgresql://explicit:5432/explicit_test", connect_timeout=7) == name
    expected_url = "postgresql://explicit:5432/explicit_test"
    assert calls == [
        item for name in ("first", "replacement") for item in (
            (name, (expected_url,), {"autocommit": True, "row_factory": dict_row}),
            (name, (expected_url,), {"row_factory": dict_row, "connect_timeout": 7}),
        )
    ]


def test_database_inputs_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = (ROOT / "app/db/db.py").read_text()
    injected = source + "\ndef injected():\n    from app.settings import settings\n"
    assert _forbidden_imports(injected, ("app.settings", "app.instance")) == {"app.settings"}
    assert _forbidden_imports(
        'def injected():\n    return __import__("app.instance.binding_ids")\n',
        ("app.instance",),
    ) == {"app.instance.binding_ids"}

    vault = tmp_path / "vault"
    vault.mkdir()
    with pytest.raises(ValueError):
        resolve_settings_file(vault, "../outside.md")
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "settings").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        resolve_settings_file(vault, "global.md")

    _clear_database_env(monkeypatch)
    attempted = []
    monkeypatch.setattr(db, "_connect", lambda *args, **kwargs: attempted.append((args, kwargs)))
    for value in ("not-a-url", "postgresql://host:bad/db", "postgresql://[broken/db", "sqlite:///db"):
        assert dsn.looks_like_prod_dsn(value)
        monkeypatch.setenv("DATABASE_URL", value)
        with pytest.raises(DatabaseUrlError) as error:
            db.conn_ro()
        assert value not in str(error.value)
        with pytest.raises(DatabaseUrlError):
            db.conn_rw()
    with pytest.raises(DatabaseUrlError):
        db.conn_ro(conninfo="")
    assert attempted == []
