"""One migrated scratch database for a PG test that needs the Alembic schema.

PG acceptance runs in shards (#6813), so a test cannot rely on another file having
created the schema in the shared `app_test_<n>` database.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from uuid import uuid4

import psycopg
import pytest

from app.db.dsn import resolve_dsn

REPO_ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def migrated_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    from alembic import command
    from alembic.config import Config

    source = resolve_dsn().replace("+psycopg", "", 1)
    name = f"app_test_migrated_{uuid4().hex}"
    dsn = f"{source.rsplit('/', 1)[0]}/{name}"
    with psycopg.connect(source, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        monkeypatch.setenv("DATABASE_URL", dsn)
        monkeypatch.setenv("DB_DSN", dsn)
        monkeypatch.setenv("STORE_BACKEND", "pg")
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(REPO_ROOT / "app" / "alembic"))
        command.upgrade(config, "head")
        yield dsn
    finally:
        with psycopg.connect(source, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
