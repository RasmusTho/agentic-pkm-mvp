from __future__ import annotations

import os
from importlib import import_module

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.database import DEFAULT_DATABASE_DSN


_VALID_BOOL_ENV_VALUES = {"1", "true", "yes", "on", "0", "false", "no", "off"}


def _normalize_bool_env(name: str) -> None:
    raw = os.environ.get(name)
    if raw is None:
        return
    if raw.strip().lower() in _VALID_BOOL_ENV_VALUES:
        return
    os.environ[name] = "false"


_normalize_bool_env("DEBUG")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    db_dsn: str = DEFAULT_DATABASE_DSN
    vector_backend: str = "pgvector"
    embed_model: str = "nomic-embed-text:latest"
    # Matches app/embedding_config.py::DEFAULT_EMBED_DIM (768) — closes the
    # EMBED_DIM/DEFAULT_EMBED_DIM drift (#2296/#2297) rather than layering a
    # third stale value alongside it. See docs/EMBEDDINGS.md :: EMBED_DIM.
    embed_dim: int = 768
    store_backend: str = "memory"

    app_version: str = "0.1.0"
    debug: bool = False
    api_key: str | None = None
    companion_trusted_proxy_hosts: str = ""
    # Companion UI container(s) trusted as the runtime's own server-side proxy
    # for the loopback/API-key-gated vault-selection routes (#3102). In the
    # documented docker-compose topology the browser reaches the api only via the
    # companion-ui container over the bridge network, so neither hop is loopback
    # and onboarding 401'd. Comma-separated hostnames/IPs/CIDRs; a hostname (e.g.
    # the compose service name `companion-ui`) is resolved to its bridge
    # address(es) and trusted by construction. Empty disables the escape hatch
    # (loopback/API-key gate only). This trusts the container's *own* call, not
    # the browser it forwards — see app/auth.py :: _is_trusted_companion_ui_proxy.
    companion_ui_proxy_hosts: str = ""
    rate_limit_enabled: bool = False
    rate_limit_redis_url: str | None = None
    rate_limit_default: str = "60/minute"
    metrics_enabled: bool = False
    agent_config_path: str = "config/agent.yaml"

    # Compatibility fields retained for older ingest/watch tooling.
    vault_dir: str = "vault"
    chunk_size: int = 800
    chunk_overlap: int = 120
    watch_dir: str = "watchfolder"
    processed_dir: str = "watchfolder/processed"
    staging_db_path: str = "storage/staging.duckdb"

    @property
    def database_url(self) -> str:
        return self.db_dsn

    @property
    def DATABASE_URL(self) -> str:
        return self.database_url

    @property
    def DEBUG(self) -> bool:
        return self.debug

    @property
    def psycopg_dsn(self) -> str:
        resolver = import_module("app.db.dsn").resolve_dsn
        return resolver(self.db_dsn)


settings = Settings()

__all__ = ["Settings", "settings"]
