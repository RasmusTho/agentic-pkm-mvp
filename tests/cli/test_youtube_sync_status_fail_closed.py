"""Failure-path proofs for the read-only YouTube status read (#6605 AC2).

Each test drives the real projection (and, where it decides the exit code, the
real command) with exactly one broken input.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import app.knowledge_acquisition.sync_observability as observed
from app.cli import cli
from app.knowledge_acquisition.sync_observability import resolve_active_vault_context
from app.knowledge_acquisition.youtube_token_store import StoredToken, YouTubeTokenStore

pytestmark = pytest.mark.not_pg

SENTINEL = "SECRET-SENTINEL-6605"
KEY = "11" * 32
OPEN_GATES = {"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True}

BINDING = SimpleNamespace(
    account_binding_id="bind-1",
    state="connected",
    reason_code=None,
    provider_channel_id="channel-1",
    scopes=(),
)


class _Rows:
    def __init__(self, *rows):
        self.rows = rows

    def list_all(self):
        return self.rows

    def get(self, _id):
        return self.rows[0] if self.rows else None


class _Quota:
    def status(self, budget):
        return {"spent_today": 1, "budget": budget, "exhausted": False}


class _Ticks:
    def get(self, key):
        from datetime import datetime, timezone

        return {"at": datetime.now(timezone.utc).isoformat()} if key == "last_tick" else None


class _Tokens:
    def has_record(self, _id):
        return True

    def get(self, _id):
        return SimpleNamespace(provider_channel_id="channel-1")


class _Broken:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise RuntimeError(f"postgresql://user:{SENTINEL}@db/app")

        return fail


@pytest.fixture
def healthy(monkeypatch: pytest.MonkeyPatch):
    """Every production collaborator healthy, so one broken input decides."""
    import app.knowledge_acquisition.acquisition_requests as requests_module
    import app.knowledge_acquisition.source_registry as registry_module
    import app.knowledge_acquisition.sync_state as state_module
    import app.knowledge_acquisition.youtube_account_binding as account_module
    import app.knowledge_acquisition.youtube_api_client as quota_module
    import app.knowledge_acquisition.youtube_token_store as token_module

    parts = {
        "sources": _Rows(),
        "queue": _Rows(),
        "accounts": _Rows(BINDING),
        "tokens": _Tokens(),
        "quota": _Quota(),
        "state": _Ticks(),
        "dead_letters": {
            "dead_lettered_count": 0,
            "oldest_undelivered_age_seconds": 0.0,
            "dead_letter_status": "pass",
        },
    }
    monkeypatch.setenv("YOUTUBE_TOKEN_STORE_KEY", KEY)
    monkeypatch.setattr(
        registry_module.SourceRegistry, "for_runtime_read_only", lambda *a, **k: parts["sources"]
    )
    monkeypatch.setattr(requests_module.AcquisitionRequests, "for_runtime", lambda *a, **k: parts["queue"])
    monkeypatch.setattr(account_module.AccountBindingStore, "for_runtime", lambda *a, **k: parts["accounts"])
    monkeypatch.setattr(token_module, "YouTubeTokenStore", lambda *a, **k: parts["tokens"])
    monkeypatch.setattr(quota_module.YouTubeQuotaStore, "for_runtime", lambda *a, **k: parts["quota"])
    monkeypatch.setattr(state_module, "for_runtime", lambda *, read_only: parts["state"] if read_only else None)
    monkeypatch.setattr(observed, "_health_contract_projection", lambda: parts["dead_letters"])
    parts["resolve_context"] = lambda: None
    monkeypatch.setattr(observed, "resolve_active_vault_context", lambda: parts["resolve_context"]())
    real_gates = observed._accepted_gates
    monkeypatch.setattr(
        observed,
        "_accepted_gates",
        lambda context: real_gates(context) if parts.get("real_gates") else dict(OPEN_GATES),
    )
    return parts


def _status() -> tuple[int, dict]:
    result = CliRunner().invoke(cli, ["youtube-sync", "status", "--json"])
    assert SENTINEL not in result.output
    return result.exit_code, json.loads(result.output)


def test_all_healthy_is_the_success_baseline(healthy) -> None:
    code, view = _status()
    assert (code, view["status"], view["reason_codes"]) == (0, "connected", [])


@pytest.mark.parametrize(
    ("part", "reason"),
    [
        ("sources", "sources_unavailable"),
        ("queue", "queue_unavailable"),
        ("accounts", "auth_unavailable"),
        ("tokens", "auth_unavailable"),
        ("quota", "quota_unavailable"),
        ("state", "runner_state_unavailable"),
    ],
)
def test_one_unreadable_store_is_never_success(healthy, part: str, reason: str) -> None:
    healthy[part] = _Broken()
    code, view = _status()
    assert code == 1 and view["ok"] is False
    assert reason in view["reason_codes"]
    if part == "sources":
        assert view["sources"] == dict.fromkeys(("total", "enabled", "degraded", "next_due_at"))
    if part == "queue":
        assert view["queue"] == dict.fromkeys(("depth", "pending", "in_progress", "dead_letters"))
    human = CliRunner().invoke(cli, ["youtube-sync", "status"])
    assert human.exit_code == 1
    if part == "sources":
        assert "sources: -/- enabled" in human.output


def test_unreadable_backoff_hides_the_next_due_time(healthy) -> None:
    class HalfBroken(_Ticks):
        def get(self, key):
            if key.startswith("backoff:"):
                raise RuntimeError(SENTINEL)
            return super().get(key)

    healthy["sources"] = _Rows(
        SimpleNamespace(
            binding_id="s1",
            collection_kind="inbox_playlist",
            enabled=True,
            poll_interval_seconds=180,
            last_attempt_at="2026-12-09T00:00:00+00:00",
            last_success_at=None,
            last_error=None,
        )
    )
    healthy["state"] = HalfBroken()
    code, view = _status()
    assert code == 1
    assert view["reason_codes"] == ["runner_state_unavailable"]
    assert view["sources"]["next_due_at"] is None


def test_several_account_bindings_are_ambiguous(healthy) -> None:
    other = SimpleNamespace(**{**vars(BINDING), "account_binding_id": "bind-2", "state": "degraded"})
    healthy["accounts"] = _Rows(BINDING, other)
    code, view = _status()
    assert (code, view["reason_codes"]) == (1, ["ambiguous_bindings"])


@pytest.mark.parametrize(
    "case",
    ["no_vault", "missing", "invalid", "no_identity", "no_receipt_log", "malformed_receipt_log"],
)
def test_unreadable_settings_never_look_like_a_deliberate_pause(
    healthy, monkeypatch: pytest.MonkeyPatch, tmp_path, case: str
) -> None:
    import app.events.outbox as outbox
    from app.vault.manager import VaultContext

    receipts = tmp_path / "outbox.jsonl"
    receipts.touch()
    monkeypatch.setattr(outbox, "default_outbox_path", lambda: receipts)
    settings = tmp_path / "vault" / "settings"
    settings.mkdir(parents=True)
    context = VaultContext(
        status="selected",
        active_vault_id="vault-1",
        active_vault_path=str(settings.parent),
        settings_path=str(settings),
        local_instance_id="local-1",
    )
    current = {"context": context}
    monkeypatch.setattr(observed, "resolve_active_vault_context", lambda: current["context"])
    healthy["real_gates"] = True

    # Control: settings that were read and keep sync off are a clean pause.
    code, view = _status()
    assert (code, view["status"], view["reason_codes"]) == (0, "paused", ["paused"])

    if case == "no_vault":
        current["context"] = None
    elif case in {"missing", "invalid"}:
        current["context"] = replace(context, status=case)
    elif case == "no_identity":
        current["context"] = VaultContext(status="selected", settings_path=str(settings))
    elif case == "no_receipt_log":
        receipts.unlink()
    else:
        receipts.write_text('{"event": broken\n', encoding="utf-8")

    code, view = _status()
    assert code == 1
    assert "settings_unavailable" in view["reason_codes"]


@pytest.mark.parametrize(
    ("filename", "identity_key"),
    [("vault.md", "vaultId"), ("local.md", "localInstanceId")],
)
def test_missing_persisted_vault_identity_is_unavailable(
    healthy, monkeypatch: pytest.MonkeyPatch, tmp_path, filename: str, identity_key: str
) -> None:
    import app.events.outbox as outbox
    import app.vault.manager as manager_module
    from app.instance.vault_registry import AppLocalSettingsStore, KnownVaultRef

    vault = tmp_path / "vault"
    settings = vault / "settings"
    settings.mkdir(parents=True)
    for name in manager_module.REQUIRED_SETTINGS_FILES:
        (settings / name).touch()
    for name, kind, key in [
        ("vault.md", "vault", "vaultId"),
        ("local.md", "local", "localInstanceId"),
    ]:
        (settings / name).write_text(
            f"---\nschema: design-handoff.{kind}.v1\n{key}: {kind}-1\n---\n",
            encoding="utf-8",
        )
    store = AppLocalSettingsStore(path=tmp_path / "app-local.md")
    store.upsert_known_vault(KnownVaultRef(ref="fixture", path=str(vault)))
    manager = manager_module.VaultManager(app_local_store=store)
    monkeypatch.setattr(manager_module, "get_vault_manager", lambda: manager)
    receipts = tmp_path / "outbox.jsonl"
    receipts.touch()
    monkeypatch.setattr(outbox, "default_outbox_path", lambda: receipts)
    healthy["real_gates"] = True
    healthy["resolve_context"] = resolve_active_vault_context

    code, view = _status()
    assert (code, view["status"], view["reason_codes"]) == (0, "paused", ["paused"])

    damaged = settings / filename
    damaged.write_text(
        "".join(
            line
            for line in damaged.read_text(encoding="utf-8").splitlines(keepends=True)
            if not line.startswith(f"{identity_key}:")
        ),
        encoding="utf-8",
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    code, view = _status()

    assert code == 1
    assert "settings_unavailable" in view["reason_codes"]
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert manager.context.status == "none"


def test_pause_is_success_only_when_nothing_else_is_wrong(healthy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observed, "_accepted_gates", lambda _context: dict.fromkeys(OPEN_GATES, False))
    assert _status()[0] == 0
    healthy["accounts"] = _Rows()
    assert _status()[0] == 1


@pytest.mark.parametrize("case", ["good", "null_record", "string_records", "wrong_key", "not_json"])
def test_only_a_usable_token_is_connected(
    healthy, monkeypatch: pytest.MonkeyPatch, tmp_path, case: str
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    path = state / "tokens.json"
    YouTubeTokenStore(path).put(
        "bind-1",
        StoredToken(
            refresh_token=SENTINEL,
            access_token=None,
            expires_at=None,
            scopes=(),
            obtained_at="2026-12-09T00:00:00+00:00",
            provider_channel_id="channel-1",
        ),
    )
    raw = {
        "null_record": '{"records": {"bind-1": null}}',
        "string_records": '{"records": "bind-1"}',
        "not_json": f"{SENTINEL}",
    }.get(case)
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    if case == "wrong_key":
        monkeypatch.setenv("YOUTUBE_TOKEN_STORE_KEY", "22" * 32)
    before = path.read_bytes()
    healthy["tokens"] = YouTubeTokenStore(path, read_only=True)

    code, view = _status()

    if case == "good":
        assert (code, view["auth"]) == (0, {"status": "connected", "reason_code": None})
    else:
        assert code == 1
        assert view["auth"]["status"] == "degraded"
        assert view["auth"]["reason_code"] in {"auth_missing", "auth_key_missing", "auth_unavailable"}
    assert path.read_bytes() == before
    assert [item.name for item in state.iterdir()] == ["tokens.json"]


class _Cursor:
    def __init__(self, sql, row):
        self.sql, self.row = sql, row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        self.sql.append(" ".join(str(statement).split()).upper())
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return []


class _Connection(_Cursor):
    def cursor(self, *args, **kwargs):
        return _Cursor(self.sql, self.row)

    def commit(self):
        raise AssertionError("a status read must not commit")

    def close(self):
        return None


def _outbox_tail(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import app.health_contract as contract

    tail = tmp_path / "outbox.jsonl"
    tail.touch()
    monkeypatch.setattr(contract, "default_outbox_path", lambda: tail)
    return tail


def test_dead_letter_fallback_is_missing_data_on_postgres(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import app.db.db as db

    tail = _outbox_tail(monkeypatch, tmp_path)

    def down(*args, **kwargs):
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr(db, "conn_ro", down)
    monkeypatch.setattr(db, "conn_rw", down)

    monkeypatch.setenv("STORE_BACKEND", "memory")
    assert observed._health_contract_projection()["dead_letter_status"] == "pass"

    monkeypatch.setenv("STORE_BACKEND", "pg")
    assert observed._health_contract_projection()["dead_letter_status"] == "unavailable"

    monkeypatch.setenv("STORE_BACKEND", "memory")
    tail.write_text("{broken\n", encoding="utf-8")
    assert observed._health_contract_projection()["dead_letter_status"] == "unavailable"

    payload = observed.collect_youtube_sync_status(gates=OPEN_GATES)
    assert "dead_letters_unavailable" in payload["reason_codes"]


def test_status_reads_issue_no_schema_ddl(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Every Postgres read path under the opt-in autocreate flag is SELECT-only."""
    import app.db.db as db
    import app.knowledge_acquisition.acquisition_requests as requests_module
    import app.knowledge_acquisition.sync_state as state_module
    import app.knowledge_acquisition.youtube_account_binding as account_module
    import app.knowledge_acquisition.youtube_api_client as quota_module

    sql: list[str] = []
    monkeypatch.setenv("STORE_BACKEND", "pg")
    monkeypatch.setenv("STORE_SCHEMA_AUTOCREATE", "1")
    _outbox_tail(monkeypatch, tmp_path)

    def refuse_rw(*args, **kwargs):
        raise AssertionError("conn_rw bootstraps the schema")

    monkeypatch.setattr(db, "conn_rw", refuse_rw)
    absent = _Connection(sql, (None,))
    monkeypatch.setattr(requests_module, "_pg_connect", lambda: absent)
    monkeypatch.setattr(account_module, "_pg_connect", lambda: absent)
    monkeypatch.setattr(quota_module, "_pg_connect", lambda: absent)
    for build in (
        lambda: requests_module.AcquisitionRequests.for_runtime(read_only=True),
        lambda: account_module.AccountBindingStore.for_runtime(read_only=True),
        lambda: quota_module.YouTubeQuotaStore.for_runtime(read_only=True),
    ):
        before = len(sql)
        with pytest.raises(Exception, match="(?i)missing"):
            build()
        assert len(sql) > before

    monkeypatch.setattr(db, "conn_ro", lambda: _Connection(sql, {"present": "youtube_sync_state", "value": {}}))
    assert state_module.for_runtime(read_only=True).get("last_tick") == {}
    monkeypatch.setattr(db, "conn_ro", lambda: _Connection(sql, {"count": 0}))
    assert observed._health_contract_projection()["dead_letter_status"] == "pass"

    assert sql and all(statement.startswith("SELECT") for statement in sql), sql


@pytest.mark.parametrize("damage", ["corrupt", "no_lock"])
def test_registry_bound_status_never_locks_or_repairs(
    monkeypatch: pytest.MonkeyPatch, tmp_path, damage: str
) -> None:
    import app.vault.manager as manager_module
    from app.instance.vault_registry import VaultRegistryStore

    root = tmp_path / "instance"
    root.mkdir(mode=0o700)
    ownership = tmp_path / "ownership"
    ownership.mkdir(mode=0o700)
    registry = VaultRegistryStore(root / "registry.md")
    registry.load()
    if damage == "corrupt":
        registry.path.write_text("not a registry", encoding="utf-8")
    else:
        registry.lock_path.unlink()
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(registry.path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(ownership))
    monkeypatch.setenv("DESIGN_HANDOFF_APP_LOCAL_SETTINGS", str(tmp_path / "app-local.md"))
    manager = manager_module.VaultManager()
    monkeypatch.setattr(manager_module, "get_vault_manager", lambda: manager)

    def snapshot():
        return {
            str(item): item.read_bytes() if item.is_file() else None for item in sorted(tmp_path.rglob("*"))
        }

    before = snapshot()
    assert observed.resolve_active_vault_context() is None
    assert snapshot() == before


def test_command_keeps_store_logging_off_stderr(
    healthy, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def noisy(*args, **kwargs):
        logging.getLogger("app.stores").error("cannot reach postgresql://user:%s@db", SENTINEL)
        raise RuntimeError(SENTINEL)

    healthy["sources"] = SimpleNamespace(list_all=noisy)
    result = CliRunner().invoke(cli, ["youtube-sync", "status"])
    assert result.exit_code == 1
    assert SENTINEL not in result.output and SENTINEL not in caplog.text

    logging.getLogger("app.stores").error("logging is back on")
    assert "logging is back on" in caplog.text


def test_control_characters_and_undelivered_hints_are_not_printed() -> None:
    from app.cli.youtube_sync import project_status

    view = project_status(
        {
            "status": "offline",
            "reason_codes": ["runner_offline"],
            "last_tick_at": "2026-12-09\x1b21:59:00+00:00",
            "suggested_actions": [{"reason_code": "runner_offline", "command_hint": "youtube-sync run"}],
        }
    )
    assert view["last_tick_at"] == "2026-12-09T21:59:00+00:00"
    assert view["suggested_actions"] == []
