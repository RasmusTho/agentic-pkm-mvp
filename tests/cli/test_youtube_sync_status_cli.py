from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from app.cli import cli

pytestmark = pytest.mark.not_pg

SENTINEL = "SECRET-SENTINEL-6605"

STABLE_KEYS = {
    "status",
    "ok",
    "reason_code",
    "reason_codes",
    "enabled",
    "runner_enabled",
    "runner_offline",
    "auth",
    "sources",
    "queue",
    "quota",
    "last_tick_at",
    "last_success_at",
    "staleness_seconds",
    "suggested_actions",
}


def _healthy_payload() -> dict:
    return {
        "status": "connected",
        "ok": True,
        "reason_code": None,
        "reason_codes": [],
        "enabled": True,
        "runner_enabled": True,
        "runner_offline": False,
        "auth": {
            "status": "connected",
            "reason_code": None,
            "binding_id": "binding-1",
            "token_record_present": True,
            "token_store_key_present": True,
        },
        "sources": {"total": 2, "enabled": 1, "degraded": 0, "next_due_at": "2026-12-09T22:00:00+00:00"},
        "queue": {"depth": 3, "pending": 2, "in_progress": 1, "dead_letters": 0},
        "quota": {"spent_today": 40, "budget": 10000, "remaining": 9960, "exhausted": False, "available": True},
        "last_tick_at": "2026-12-09T21:59:00+00:00",
        "last_success_at": "2026-12-09T21:58:00+00:00",
        "staleness_seconds": 60,
        "suggested_actions": [],
    }


def _use_payload(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    import app.knowledge_acquisition.sync_observability as observed

    monkeypatch.setattr(observed, "resolve_active_vault_context", lambda: None)
    monkeypatch.setattr(observed, "collect_youtube_sync_status", lambda **_: payload)


def test_registered_status_command_has_stable_safe_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_payload(monkeypatch, _healthy_payload())
    runner = CliRunner()

    result = runner.invoke(cli, ["youtube-sync", "status", "--json"])

    assert result.exit_code == 0, result.output
    view = json.loads(result.output)
    assert set(view) == STABLE_KEYS
    assert view["status"] == "connected" and view["ok"] is True
    assert view["auth"] == {"status": "connected", "reason_code": None}
    assert view["sources"] == {"total": 2, "enabled": 1, "degraded": 0, "next_due_at": "2026-12-09T22:00:00+00:00"}
    assert view["queue"] == {"depth": 3, "pending": 2, "in_progress": 1, "dead_letters": 0}
    assert view["quota"] == {"spent_today": 40, "budget": 10000, "remaining": 9960, "exhausted": False, "available": True}
    assert "binding-1" not in result.output

    human = runner.invoke(cli, ["youtube-sync", "status"])
    assert human.exit_code == 0, human.output
    assert "YouTube sync: connected" in human.output
    assert "sources: 1/2 enabled" in human.output
    assert "queue: depth 3" in human.output
    assert "quota: 40/10000" in human.output

    # Deliberately paused with nothing else wrong is not a failure.
    paused = _healthy_payload() | {"status": "paused", "ok": False, "reason_code": "paused", "reason_codes": ["paused"]}
    _use_payload(monkeypatch, paused)
    assert runner.invoke(cli, ["youtube-sync", "status", "--json"]).exit_code == 0


def test_degraded_status_and_secret_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _healthy_payload() | {
        "status": "degraded",
        "ok": False,
        "reason_code": "auth_revoked",
        "reason_codes": ["auth_revoked", SENTINEL, "sources_unavailable"],
        "latest_error": {"reason_code": SENTINEL, "detail": SENTINEL},
        "health_contract": {"note": SENTINEL},
        "channel": SENTINEL,
        "unsupported": {"nested": [SENTINEL]},
        "auth": {"status": SENTINEL, "reason_code": SENTINEL, "binding_id": SENTINEL, "token": SENTINEL},
        "sources": {"total": SENTINEL, "enabled": 1, "degraded": 1, "next_due_at": SENTINEL, "extra": SENTINEL},
        "queue": {"depth": 1, "pending": 1, "in_progress": 0, "dead_letters": 0, "oldest_pending_at": SENTINEL},
        "quota": {"spent_today": None, "budget": None, "remaining": None, "exhausted": False, "available": False},
        "last_tick_at": SENTINEL,
        "suggested_actions": [
            {"reason_code": "auth_revoked", "command_hint": "youtube-auth connect"},
            {"reason_code": SENTINEL, "command_hint": SENTINEL},
        ],
    }
    _use_payload(monkeypatch, payload)
    runner = CliRunner()

    for args in (["youtube-sync", "status", "--json"], ["youtube-sync", "status"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 1, result.output
        assert SENTINEL not in result.output

    view = json.loads(runner.invoke(cli, ["youtube-sync", "status", "--json"]).output)
    assert set(view) == STABLE_KEYS
    assert view["status"] == "degraded" and view["ok"] is False
    assert view["reason_codes"] == ["auth_revoked", "unknown_reason", "sources_unavailable"]
    assert view["auth"] == {"status": None, "reason_code": "unknown_reason"}
    assert view["sources"]["total"] is None and view["sources"]["next_due_at"] is None
    assert view["quota"]["available"] is False
    assert view["suggested_actions"] == [{"reason_code": "auth_revoked", "command_hint": "youtube-auth connect"}]

    # An unknown state or a "connected" payload that still carries reasons is
    # never reported as success.
    _use_payload(monkeypatch, _healthy_payload() | {"status": SENTINEL})
    result = runner.invoke(cli, ["youtube-sync", "status", "--json"])
    assert result.exit_code == 1 and json.loads(result.output)["status"] == "degraded"
    _use_payload(monkeypatch, _healthy_payload() | {"reason_codes": ["quota_unavailable"]})
    assert runner.invoke(cli, ["youtube-sync", "status", "--json"]).exit_code == 1

    # A projection that raises is a bounded, secret-free status_unavailable.
    import app.knowledge_acquisition.sync_observability as observed

    def explode(**_):
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr(observed, "collect_youtube_sync_status", explode)
    result = runner.invoke(cli, ["youtube-sync", "status", "--json"])
    assert result.exit_code == 1
    assert SENTINEL not in result.output
    assert json.loads(result.output)["reason_codes"] == ["status_unavailable"]


def test_production_read_only_projection_does_not_mutate_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The real command over the real projection: read-only collaborators only.

    No collaborator is injected into the projection; each production
    constructor is observed and refuses anything but its read-only form, and
    the stores that cannot be read must fail the command closed.
    """
    import app.knowledge_acquisition.acquisition_requests as requests_module
    import app.knowledge_acquisition.source_registry as registry_module
    import app.knowledge_acquisition.sync_observability as observed
    import app.knowledge_acquisition.youtube_account_binding as account_module
    import app.knowledge_acquisition.youtube_api_client as quota_module
    import app.knowledge_acquisition.youtube_token_store as token_module
    import app.vault.manager as manager_module
    from app.instance.vault_registry import AppLocalSettingsStore

    settings_path = tmp_path / "app-local.md"
    manager = manager_module.VaultManager(app_local_store=AppLocalSettingsStore(path=settings_path))
    monkeypatch.setattr(manager_module, "get_vault_manager", lambda: manager)

    real_registry = registry_module.SourceRegistry.for_runtime_read_only
    real_requests = requests_module.AcquisitionRequests.for_runtime
    real_accounts = account_module.AccountBindingStore.for_runtime
    real_quota = quota_module.YouTubeQuotaStore.for_runtime
    calls: list[str] = []

    def mutating(name):
        def refuse(*args, **kwargs):
            raise AssertionError(f"{name} constructed in a mutating form")

        return refuse

    def read_only(name, real):
        def build(*args, **kwargs):
            if kwargs.get("read_only") is not True:
                raise AssertionError(f"{name} constructed without read_only")
            calls.append(name)
            return real(*args, **kwargs)

        return build

    def registry_read_only(*args, **kwargs):
        calls.append("sources")
        return real_registry(*args, **kwargs)

    def token_store(*args, **kwargs):
        if kwargs.get("read_only") is not True:
            raise AssertionError("token store constructed without read_only")
        calls.append("tokens")
        raise token_module.OAuthStateMigrationError(f"legacy state at /private/{SENTINEL}")

    monkeypatch.setattr(registry_module.SourceRegistry, "for_runtime", mutating("source registry"))
    monkeypatch.setattr(registry_module.SourceRegistry, "for_runtime_read_only", registry_read_only)
    monkeypatch.setattr(requests_module.AcquisitionRequests, "for_runtime", read_only("queue", real_requests))
    monkeypatch.setattr(account_module.AccountBindingStore, "for_runtime", read_only("accounts", real_accounts))
    monkeypatch.setattr(quota_module.YouTubeQuotaStore, "for_runtime", read_only("quota", real_quota))
    monkeypatch.setattr(token_module, "YouTubeTokenStore", token_store)

    def unreadable_list_all(self):
        raise RuntimeError(f"postgresql://user:{SENTINEL}@db/app")

    monkeypatch.setattr(registry_module.SourceRegistry, "list_all", unreadable_list_all)
    monkeypatch.setattr(
        observed, "_DEFAULT_GATES", {"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True}
    )

    result = CliRunner().invoke(cli, ["youtube-sync", "status", "--json"])

    assert result.exit_code == 1, result.output
    assert SENTINEL not in result.output
    view = json.loads(result.output)
    assert view["ok"] is False and view["status"] != "connected"
    assert {"sources_unavailable", "auth_unavailable"} <= set(view["reason_codes"])
    assert set(calls) == {"sources", "queue", "accounts", "quota", "tokens"}
    assert not settings_path.exists()
    assert manager.context.status == "none"
