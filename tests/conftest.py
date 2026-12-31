from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest


def _marker_expr(argv: list[str]) -> str:
    for i, arg in enumerate(argv):
        if arg == "-m" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("-m") and len(arg) > 2:
            return arg[2:]
    return ""


def _normalize_debug_env() -> None:
    raw = os.environ.get("DEBUG")
    if raw is None:
        return
    if raw.strip().lower() in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        return
    # Test collection imports settings early; keep invalid local shell values
    # from breaking pytest bootstrap.
    os.environ["DEBUG"] = "false"


# Keep the repo's default unit-test run deterministic even if the developer has
# DATABASE_URL/DB_DSN exported in their shell.
#
# This is intentionally evaluated before importing app modules.
_mark_expr = _marker_expr(sys.argv).strip().lower()
_normalize_debug_env()
if "not pg" in _mark_expr:
    os.environ["STORE_BACKEND"] = "memory"
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("DB_DSN", None)


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_legacy_settings_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests that exercise an explicit override set it after this fixture runs.
    monkeypatch.delenv("DESIGN_HANDOFF_APP_LOCAL_SETTINGS", raising=False)


@dataclass
class StoredObject:
    kind: str | None
    source_ref: str | None
    payload: dict[str, Any]
    embedding: list[float]
    model: str


class StubVectorIndex:
    def __init__(self) -> None:
        self.store: dict[UUID, StoredObject] = {}

    def upsert(
        self,
        *,
        object_id: UUID,
        kind: str | None,
        source_ref: str | None,
        payload: dict[str, Any],
        embedding: Sequence[float],
        model: str,
        identity: Any | None = None,
    ) -> None:
        self.store[object_id] = StoredObject(
            kind=kind,
            source_ref=source_ref,
            payload=dict(payload),
            embedding=list(embedding),
            model=model,
        )

    def query(
        self,
        *,
        embedding: Sequence[float],
        k: int = 10,
        filters: dict[str, Any] | None = None,
    ) -> list[Any]:
        if not self.store:
            return []
        query_vec = list(embedding)
        results: list[Any] = []
        for object_id, stored in self.store.items():
            if filters and not all(stored.payload.get(k) == v for k, v in filters.items()):
                continue
            score = sum(a * b for a, b in zip(query_vec, stored.embedding, strict=False))
            from app.search.vector_index import VectorResult  # noqa: PLC0415

            results.append(VectorResult(object_id=object_id, score=score, payload=stored.payload))
        results.sort(key=lambda item: item.score, reverse=True)
        return results[:k]


@pytest.fixture
def stub_index(monkeypatch: pytest.MonkeyPatch) -> StubVectorIndex:
    import app.search as search_module  # noqa: PLC0415
    import app.search.service as search_service_module  # noqa: PLC0415
    from app.search import get_vector_index as original_get_vector_index  # noqa: PLC0415

    index = StubVectorIndex()

    def _get_index() -> StubVectorIndex:
        return index

    monkeypatch.setattr(search_module, "get_vector_index", _get_index)
    monkeypatch.setattr(search_service_module, "get_vector_index", _get_index)
    if hasattr(original_get_vector_index, "cache_clear"):
        original_get_vector_index.cache_clear()
    return index


@pytest.fixture
def clean_llm_env(monkeypatch: pytest.MonkeyPatch):
    """Ensure a clean LLM environment for each test."""

    from app.config import llm as llm_config

    keys = [
        "LLM_PROVIDER",
        "LLM_MODEL",
        "EMBED_PROFILE",
        "EMBED_MODEL",
        "LLM_FORCE_PROVIDER",
        "LLM_FORCE_MODEL",
        "LLM_PROVIDER_ENFORCE",
        "OLLAMA_HOST",
        "OLLAMA_URL",
        "OPENAI_API_KEY",
        "OPENAI_BASE",
        "OPENAI_BASE_URL",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE",
    ]
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(llm_config, "_ACTIVE_PROVIDER", None)
    yield monkeypatch


@pytest.fixture
def product_model_access_gateway(monkeypatch: pytest.MonkeyPatch):
    """Deterministic Mac-portal fake for Product tests that are not API tests."""
    import os
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from app.components.llm import fabric
    from app.model_access.catalog import CatalogModelDescriptor, CatalogSnapshot
    from app.model_access.codex_remote_transport import RemoteCatalogError
    from app.model_access.remote_contract import (
        CatalogResponse,
        CompletionResponse,
        CompletionRouteIdentity,
        EmbeddingRouteIdentity,
        PreflightResponse,
        ProductCatalogRequest,
        ProductEmbeddingResponse,
    )
    from llm_contract import ModelCapabilities

    from app.components.llm.router import LLMRouter

    original_router_route = LLMRouter.route

    def _route_for_fixture(self, intent):
        if intent.task_kind not in {"embed", "extract.summary"}:
            return original_router_route(self, intent)
        if os.getenv("LLM_FORCE_PROVIDER") or os.getenv("LLM_FORCE_MODEL"):
            return original_router_route(self, intent)
        with monkeypatch.context() as scoped:
            scoped.setenv("LLM_FORCE_PROVIDER", "mock")
            return original_router_route(self, intent)

    monkeypatch.setattr(LLMRouter, "route", _route_for_fixture)

    class _Gateway:
        def __init__(self) -> None:
            self.preflight_requests: list[object] = []
            self.completion_requests: list[object] = []
            self.embedding_requests: list[object] = []
            self.completion_content: str | Callable[[object], str] = "fixture Product answer"
            self.completion_usage = None
            self.embedding_error: Exception | None = None
            self._routes: dict[str, CompletionRouteIdentity] = {}

        @staticmethod
        def _completion_route(provider: str, model: str) -> CompletionRouteIdentity:
            if provider == "openai":
                transport_id = "codex_cli" if model.endswith("-luna") else "openai_api"
            elif provider == "ollama":
                transport_id = "ollama_http"
            elif provider == "anthropic":
                transport_id = "anthropic_api"
            else:
                transport_id = "deepseek_api"
            return CompletionRouteIdentity(
                provider=provider,
                model=model,
                transport_id=transport_id,
                catalog_snapshot_ref=f"catalog.{provider}_{transport_id}",
                catalog_snapshot_hash="sha256:" + "a" * 64,
            )

        def preflight_product(self, request):
            self.preflight_requests.append(request)
            route = self._completion_route(request.provider, request.model)
            receipt = SimpleNamespace(
                receipt_id=f"fixture-{len(self.preflight_requests)}",
                failure_before_selection=None,
            )
            self._routes[receipt.receipt_id] = route
            return SimpleNamespace(
                response=PreflightResponse(route=route, preflight_status="passed"),
                receipt=receipt,
            )

        def catalog(self, request):
            if not isinstance(request, ProductCatalogRequest) or request.provider != "openai":
                raise RemoteCatalogError("catalog_unavailable")
            now = datetime.now(timezone.utc)
            snapshot = CatalogSnapshot.create(
                provider="openai",
                transport_id="codex_cli",
                source_id="fixture_model_catalog",
                fetched_at=now,
                models=(
                    CatalogModelDescriptor(
                        provider="openai",
                        model="gpt-5.6-luna",
                        transports=("codex_cli",),
                        capabilities=ModelCapabilities(
                            structured_output=True,
                            system_prompt_channel=True,
                        ),
                        reasoning_efforts=("low", "xhigh"),
                        release_at=now - timedelta(seconds=1),
                    ),
                    CatalogModelDescriptor(
                        provider="openai",
                        model="gpt-6-luna",
                        transports=("codex_cli",),
                        capabilities=ModelCapabilities(
                            structured_output=True,
                            system_prompt_channel=True,
                        ),
                        reasoning_efforts=("low", "xhigh"),
                        release_at=now,
                    ),
                ),
            )
            return CatalogResponse(snapshot=snapshot)

        def discard_product_path_receipt(self, receipt) -> None:
            if receipt is not None:
                self._routes.pop(receipt.receipt_id, None)

        def complete_product_selected_path(self, request, *, receipt):
            self.completion_requests.append(request)
            route = self._routes.pop(receipt.receipt_id)
            content = (
                self.completion_content(request)
                if callable(self.completion_content)
                else self.completion_content
            )
            return CompletionResponse(
                route=route,
                content=content,
                dispatched_reasoning_effort=request.reasoning_effort,
                usage=self.completion_usage,
            )

        def embed_product(self, request):
            self.embedding_requests.append(request)
            if self.embedding_error is not None:
                raise self.embedding_error
            if request.provider == "gemini":
                transport_id = "gemini_api"
            elif request.provider == "ollama":
                transport_id = "ollama_http"
            else:
                transport_id = "mock"
            route = EmbeddingRouteIdentity(
                provider=request.provider,
                model=request.model,
                transport_id=transport_id,
                catalog_snapshot_ref=f"catalog.{request.provider}_{transport_id}",
                catalog_snapshot_hash="sha256:" + "a" * 64,
            )
            return SimpleNamespace(
                response=ProductEmbeddingResponse(
                    route=route,
                    dimensions=request.dimensions,
                    vector=tuple([0.125] * request.dimensions),
                ),
                selected_path_profile="ygg_vlan_primary",
            )

        def close(self) -> None:
            return None

    gateway = _Gateway()
    monkeypatch.setattr(fabric, "_new_executor_path_router", lambda **_kwargs: gateway)
    return gateway


@pytest.fixture(autouse=True)
def force_memory_store_for_non_pg(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Keep non-PG cases independent of persistent and prior in-memory stores."""

    from app.stores import reset_memory_store_backend

    non_pg = request.node.get_closest_marker("pg") is None
    if non_pg:
        monkeypatch.setenv("STORE_BACKEND", "memory")
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("DB_DSN", raising=False)
        reset_memory_store_backend()
    try:
        yield monkeypatch
    finally:
        if non_pg:
            # This clears only memory singletons, never the PostgreSQL backend.
            reset_memory_store_backend()


@pytest.fixture(autouse=True)
def store_schema_autocreate_for_pg_tests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
):
    """Explicit create-on-demand opt-in for pg-marked tests (KERNEL-04, #2766).

    Production store schema is migration-owned; ``_ensure_tables()`` is
    assert-only unless STORE_SCHEMA_AUTOCREATE is set. Test databases keep
    create-on-demand through this explicit fixture opt-in.
    """

    if (
        request.node.get_closest_marker("pg") is not None
        and os.getenv("STORE_SCHEMA_AUTOCREATE") is None
    ):
        monkeypatch.setenv("STORE_SCHEMA_AUTOCREATE", "1")
    yield monkeypatch


@pytest.fixture(autouse=True)
def default_vault_layout_env(monkeypatch: pytest.MonkeyPatch):
    """Provide explicit test defaults for vault layout env.

    Runtime code must not assume folder names; tests set explicit defaults to
    keep behavior deterministic and avoid implicit fallbacks.

    This fixture never overrides a value that is already set.
    """

    if os.getenv("VAULT_SYSTEM_DIR_REL") is None:
        monkeypatch.setenv("VAULT_SYSTEM_DIR_REL", "⚙️ System")
    if os.getenv("VAULT_INBOX_DIR_REL") is None:
        monkeypatch.setenv("VAULT_INBOX_DIR_REL", "📥 Inbox")
    if os.getenv("VAULT_DESK_DIR_REL") is None:
        monkeypatch.setenv("VAULT_DESK_DIR_REL", "🛠️ Workbench")

    yield monkeypatch


@pytest.fixture(autouse=True)
def _reset_retrieval_tuning_cache():
    """Reset the RetrievalTuning process cache (ADR-0059 D3, #3404) around every test.

    Production code resolves this once per process from settings + env; tests monkeypatch
    RERANK_*/RETRIEVAL_* env vars per-case, so the cache must not leak a stale resolution from one
    test into the next.
    """

    from app.retrieval.tuning import reset_retrieval_tuning_cache

    reset_retrieval_tuning_cache()
    yield
    reset_retrieval_tuning_cache()


@pytest.fixture(autouse=True)
def _uncached_default_health_diagnostics(monkeypatch: pytest.MonkeyPatch):
    """Evaluate DEFAULT_CONTRACT diagnostics live in tests (#6737).

    Production serves product readiness and the index doctor from a short cache;
    tests monkeypatch those seams between /readyz calls and must see each change.
    """

    from app.health_contract import DEFAULT_CONTRACT

    DEFAULT_CONTRACT.diagnostic_cache.clear()
    monkeypatch.setattr(DEFAULT_CONTRACT.diagnostic_cache, "ttl_seconds", 0.0)
    yield
    DEFAULT_CONTRACT.diagnostic_cache.clear()


@pytest.fixture(autouse=True)
def _reset_decisions_schema_assertion_memo():
    """Keep schema-mutating tests fail-loud across process-global preflight memoization."""

    from app.db.decisions_schema import reset_decisions_schema_assertion_memo

    reset_decisions_schema_assertion_memo()
    yield
    reset_decisions_schema_assertion_memo()


def pytest_addoption(parser) -> None:
    """Provide minimal timeout flags when pytest-timeout is unavailable."""

    group = parser.getgroup("timeout", "timeout control")
    try:
        group.addoption(
            "--timeout",
            action="store",
            type=float,
            dest="timeout",
            default=None,
            help="No-op stub for pytest-timeout's --timeout option.",
        )
    except ValueError:
        pass
    try:
        group.addoption(
            "--timeout-method",
            action="store",
            dest="timeout_method",
            default="signal",
            help="No-op stub for pytest-timeout's --timeout-method option.",
        )
    except ValueError:
        pass
    try:
        group.addoption(
            "--faulthandler-timeout",
            action="store",
            type=float,
            dest="faulthandler_timeout",
            default=None,
            help="No-op stub for pytest-faulthandler's --faulthandler-timeout option.",
        )
    except ValueError:
        pass


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "pg: marks tests requiring Postgres")

    # Fail loud if a non-zero --timeout was requested but the real pytest-timeout
    # plugin is not active. Otherwise the no-op stub above silently absorbs the
    # flag and the suite runs with NO per-test timeout — exactly the failure mode
    # behind the intermittent 22-min CI hangs (#2259): a hung test then has no
    # safety net at all. A missing/incompatible pytest-timeout must break the
    # build, not quietly disarm the watchdog.
    requested = getattr(config.option, "timeout", None)
    plugins = config.pluginmanager
    has_real_timeout = plugins.hasplugin("timeout") or plugins.hasplugin("pytest_timeout")
    if requested and not has_real_timeout:
        raise pytest.UsageError(
            f"--timeout={requested} was requested but the pytest-timeout plugin "
            "is not active; the per-test hang watchdog is disarmed. Install "
            "pytest-timeout (see dev-requirements.txt) or remove the --timeout "
            "flag. Refusing to run unguarded — see #2259."
        )

    # Must run here, before the first test module is imported (#4573).
    _refuse_prod_dsn_before_any_import()
    _install_pg_connection_guard()


# --------------------------------------------------------------------------
# pg-lane database resolution guard (#4573)
#
# The pg lane runs destructive DDL, TRUNCATE, and CREATE/DROP DATABASE against
# whatever DATABASE_URL/DB_DSN resolves to. It used to carry an autouse default
# of `postgresql://app:app@127.0.0.1:15432/app` — a DSN the repo's own
# `app.db.dsn.looks_like_prod_dsn` classifies as production on both criteria —
# so a bare `pytest -m pg` targeted prod. The resolution contract is now
# explicit-or-nothing.
#
# The prod refusal lives in `pytest_configure`, NOT in a collection hook. Test
# modules can run connection probes at import time (`tests/conftest_guards/
# import_time_probe.py` evaluates `pg_available()` in a `skipif`, which
# opens a real connection), and every import happens *after* collection starts.
# A collection-time check therefore refuses only after the suite has already
# dialled production. `pytest_configure` runs before the first test module is
# imported, and it does not depend on which items were collected — so it also
# behaves under pytest-xdist, where the controller never collects.
#
# Every scratch-database factory under tests/ derives its admin DSN from
# `app.db.dsn.resolve_dsn()`, i.e. from exactly the environment checked here, so
# this single gate also stops CREATE/DROP DATABASE against a prod server.
# --------------------------------------------------------------------------

_PG_LANE_SCRATCH_HINT = "DATABASE_URL=postgresql://app:app@127.0.0.1:15434/app_test"

_PG_DSN_UNSET_REASON = (
    "no database configured for the pg lane: set DATABASE_URL or DB_DSN to an "
    "explicit non-production Postgres before running pg-marked tests, e.g. "
    f"{_PG_LANE_SCRATCH_HINT}. This lane has no default target on purpose "
    "(#4573) — it runs destructive DDL, TRUNCATE, and CREATE/DROP DATABASE."
)


def _looks_like_prod_test_dsn(dsn: str) -> bool:
    """Classify the effective libpq target without changing the shared guard.

    Issue #4573 requires the existing ``looks_like_prod_dsn`` guard to remain
    unchanged. Psycopg's parser closes the test-only gap for URI query options,
    percent encoding, and whitespace around keyword assignments.
    """

    from app.db.dsn import looks_like_prod_dsn, resolve_dsn

    if looks_like_prod_dsn(dsn):
        return True
    try:
        from psycopg.conninfo import conninfo_to_dict

        effective = conninfo_to_dict(resolve_dsn(dsn))
    except Exception:
        # A configured target the guard cannot understand is not safe enough
        # for a destructive test lane.
        return True

    # A libpq service can supply host, port, database, and credentials from an
    # external file. Its effective target is not visible in conninfo, so a
    # destructive lane must treat service indirection as unsafe rather than
    # accepting an apparently harmless explicit DSN.
    if str(effective.get("service", "") or "").strip():
        return True

    dbname = str(effective.get("dbname", "") or "").strip()
    ports = str(effective.get("port", "") or "").split(",")
    return dbname == "app" or any(port.strip() == "15432" for port in ports)


def _prod_dsn_abort_message(*, variable: str = "DATABASE_URL/DB_DSN") -> str:
    return (
        f"Refusing to run pg-marked tests: {variable} resolves to a "
        "production-looking database. The configured connection value is "
        "not echoed because it may contain credentials. "
        "app.db.dsn.looks_like_prod_dsn flags a DSN whose database name is "
        "exactly 'app' or whose port is the prod-published 15432. The pg lane "
        "runs destructive DDL, TRUNCATE, and CREATE/DROP DATABASE against the "
        f"resolved server. Point it at a scratch database, e.g. "
        f"{_PG_LANE_SCRATCH_HINT} (#4573)."
    )


def _refuse_prod_dsn_before_any_import() -> None:
    """Abort the session if any configured DSN points at production.

    Three writers, not one. `DATABASE_URL`/`DB_DSN` is the documented pair, but
    `app/config/database.py :: resolve_runtime_database_url` is a *second*
    resolver behind `app/db/db.py :: conn_rw`, fed by `PKM_DB_HOST`,
    `PKM_DB_PORT`, `PKM_DB_NAME_*` and `POSTGRES_*`. A run with
    `PKM_DB_HOST=127.0.0.1 PKM_DB_PORT=15432` and no `DATABASE_URL` reaches
    production through `conn_rw()` while the first pair looks unconfigured.
    `BUILDEROPS_DATABASE_URL` is a third, with its own CREATE SCHEMA path.
    """

    from app.config.database import explicit_runtime_database_url
    from app.db.dsn import resolve_dsn

    control_plane = os.getenv("BUILDEROPS_DATABASE_URL", "").strip()
    if control_plane and _looks_like_prod_test_dsn(control_plane):
        raise pytest.UsageError(_prod_dsn_abort_message(variable="BUILDEROPS_DATABASE_URL"))

    dsn = resolve_dsn()
    if dsn and _looks_like_prod_test_dsn(dsn):
        raise pytest.UsageError(_prod_dsn_abort_message())

    runtime_env = {
        key: value for key, value in os.environ.items() if key not in {"DATABASE_URL", "DB_DSN"}
    }
    runtime_dsn = explicit_runtime_database_url(runtime_env)
    if runtime_dsn and _looks_like_prod_test_dsn(runtime_dsn):
        raise pytest.UsageError(_prod_dsn_abort_message(variable="PKM_DB_* / POSTGRES_*"))

    if os.getenv("PGSERVICE", "").strip() or os.getenv("PGSERVICEFILE", "").strip():
        raise pytest.UsageError(
            "Refusing to run pg-marked tests: PGSERVICE/PGSERVICEFILE configures "
            "libpq service indirection whose effective target cannot be inspected "
            "safely before test imports. The service name and file are not echoed "
            "because they may lead to credential material. Unset both variables "
            "and name an explicit "
            f"non-production DATABASE_URL instead, e.g. {_PG_LANE_SCRATCH_HINT} "
            "(#4573)."
        )

    # A safe primary/runtime DSN does not neutralise callers that pass an empty
    # conninfo and therefore consume libpq's ambient variables.
    ambient = _ambient_libpq_target()
    if ambient and _looks_like_prod_test_dsn(ambient):
        raise pytest.UsageError(_prod_dsn_abort_message(variable="PGHOST/PGPORT/PGDATABASE"))


_PSYCOPG_CLIENT_ONLY_KWARGS = {
    "autocommit",
    "prepare_threshold",
    "context",
    "row_factory",
    "cursor_factory",
}


def _guard_pg_connection_target(
    conninfo: object = "", connection_kwargs: dict[str, object] | None = None
) -> None:
    """Refuse production again at the connection side-effect boundary.

    The pre-import check protects inherited configuration, but a test can
    mutate environment variables or assemble conninfo after pytest_configure.
    Re-evaluating every writer immediately before psycopg connects makes those
    late and dynamic values safe without pretending a static AST census can
    model arbitrary Python control flow.
    """

    _refuse_prod_dsn_before_any_import()

    # Psycopg accepts every libpq connection parameter as a keyword argument;
    # those parameters augment or override the positional conninfo. Classify
    # the same effective target psycopg will use, not only the first argument.
    try:
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        target = make_conninfo(str(conninfo or ""), **(connection_kwargs or {}))
        effective = conninfo_to_dict(target)
    except Exception:
        # An indeterminate target is never safe for a destructive test lane.
        raise pytest.UsageError(
            _prod_dsn_abort_message(variable="psycopg connection target")
        ) from None

    host = str(effective.get("host", "") or "").strip()
    hostaddr = str(effective.get("hostaddr", "") or "").strip()
    hosts = host.split(",") if host else []
    hostaddrs = hostaddr.split(",") if hostaddr else []

    # Empty members are significant in libpq multi-host lists: a position with
    # neither host nor hostaddr selects the platform default (a Unix socket on
    # Unix). Keep list positions aligned instead of filtering empty strings.
    mismatched_lists = bool(hosts and hostaddrs and len(hosts) != len(hostaddrs))
    implicit_or_socket_target = not hosts and not hostaddrs
    for index in range(max(len(hosts), len(hostaddrs))):
        candidate_host = hosts[index].strip() if index < len(hosts) else ""
        candidate_hostaddr = hostaddrs[index].strip() if index < len(hostaddrs) else ""
        if candidate_host.startswith(("/", "@")) or (
            not candidate_host and not candidate_hostaddr
        ):
            implicit_or_socket_target = True
            break

    if mismatched_lists or implicit_or_socket_target or _looks_like_prod_test_dsn(target):
        raise pytest.UsageError(_prod_dsn_abort_message(variable="psycopg connection target"))


def _install_pg_connection_guard() -> None:
    """Guard all three distinct psycopg connection entry points once."""

    import psycopg

    if getattr(psycopg, "_pkm_test_connection_guard_installed", False):
        return

    module_connect = psycopg.connect
    sync_connect = psycopg.Connection.connect.__func__
    async_connect = psycopg.AsyncConnection.connect.__func__

    def connection_kwargs(kwargs: dict[str, object]) -> dict[str, object]:
        return {
            key: value
            for key, value in kwargs.items()
            if key not in _PSYCOPG_CLIENT_ONLY_KWARGS
        }

    def guarded_module_connect(conninfo: str = "", *args, **kwargs):
        _guard_pg_connection_target(conninfo, connection_kwargs(kwargs))
        return module_connect(conninfo, *args, **kwargs)

    def guarded_sync_connect(owner, conninfo: str = "", *args, **kwargs):
        _guard_pg_connection_target(conninfo, connection_kwargs(kwargs))
        return sync_connect(owner, conninfo, *args, **kwargs)

    def guarded_async_connect(owner, conninfo: str = "", *args, **kwargs):
        _guard_pg_connection_target(conninfo, connection_kwargs(kwargs))
        return async_connect(owner, conninfo, *args, **kwargs)

    psycopg.connect = guarded_module_connect
    psycopg.Connection.connect = classmethod(guarded_sync_connect)
    psycopg.AsyncConnection.connect = classmethod(guarded_async_connect)
    psycopg._pkm_test_connection_guard_installed = True


def _ambient_libpq_target() -> str:
    """The DSN libpq would synthesise from its own environment, if any.

    `psycopg.connect("")` is not "no target": libpq fills the blanks from
    `PGHOST`/`PGPORT`/`PGDATABASE`. A run with those exported at the production
    values reaches production through any caller that hands an empty conninfo
    down, without `DATABASE_URL` ever being set.

    `PGHOSTADDR` is independent of `PGHOST`, and an unset host still permits a
    Unix-socket connection. Therefore every explicitly named ambient target
    field participates: host, hostaddr, port, database, or user (whose value is
    also libpq's default database name). An entirely absent ambient target is
    the only case that returns "".
    """

    host = os.getenv("PGHOST", "").strip()
    hostaddr = os.getenv("PGHOSTADDR", "").strip()
    port = os.getenv("PGPORT", "").strip()
    dbname = os.getenv("PGDATABASE", "").strip()
    user = os.getenv("PGUSER", "").strip()
    if not any((host, hostaddr, port, dbname, user)):
        return ""
    try:
        from psycopg.conninfo import make_conninfo

        fields = {
            key: value
            for key, value in {
                "host": host,
                "hostaddr": hostaddr,
                "port": port,
                "user": user,
                "dbname": dbname or user,
            }.items()
            if value
        }
        return make_conninfo(**fields)
    except Exception:
        # Malformed configured ambient state is indeterminate, never safe for
        # a destructive lane. A schemeless value fails closed in the classifier.
        return "configured ambient libpq target could not be parsed"


def _is_builderops_dsn_consumer(item: object) -> bool:
    path = getattr(item, "path", None)
    if path is None:
        return False
    resolved = Path(path).resolve()
    try:
        resolved.relative_to(ROOT / "tests" / "builderops" / "control_plane")
    except ValueError:
        return False
    return True


def pytest_collection_modifyitems(config, items) -> None:
    """Skip pg-marked tests when no database was named, with a stated reason."""

    from app.db.dsn import resolve_dsn

    primary_configured = bool(resolve_dsn())
    builderops_configured = bool(os.getenv("BUILDEROPS_DATABASE_URL", "").strip())
    skip_pg = pytest.mark.skip(reason=_PG_DSN_UNSET_REASON)
    for item in items:
        if item.get_closest_marker("pg") is None:
            continue
        if primary_configured:
            continue
        if builderops_configured and _is_builderops_dsn_consumer(item):
            continue
        else:
            item.add_marker(skip_pg)


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    """Make an unconfigured pg lane loud rather than a silent run of 's'.

    Driven by the skip reports themselves rather than by state stashed during
    collection: under pytest-xdist the collection hook runs in the workers while
    this summary runs in the controller, so anything stashed on the worker's
    config is invisible here. Reports cross that boundary; config stashes do
    not. Reading the reports also means no banner is printed for a run that
    simply had no pg tests in it.
    """

    skipped = terminalreporter.stats.get("skipped", [])
    if not any(_PG_DSN_UNSET_REASON in str(report.longrepr) for report in skipped):
        return
    terminalreporter.write_sep("=", "pg lane skipped", red=True, bold=True)
    terminalreporter.write_line(_PG_DSN_UNSET_REASON)
