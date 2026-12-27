from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.observability import status_service
from app.observability.status_model import YouTubeSyncStatus

pytestmark = pytest.mark.not_pg


def test_status_slice_wired_into_system_status(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = YouTubeSyncStatus(
        status="connected",
        ok=True,
        auth_status="connected",
        sources={"total": 1, "enabled": 1, "degraded": 0},
        queue={"depth": 2, "dead_letters": 0},
        quota={"spent_today": 2, "budget": 10000, "exhausted": False},
    )
    from app.ops.host_secret_bootstrap import load_runtime_secret_values

    def status_slice(runtime_secret_lookup):
        assert runtime_secret_lookup is load_runtime_secret_values
        return expected

    monkeypatch.setattr(status_service, "_get_youtube_sync_status", status_slice)

    response = TestClient(app).get("/api/status")

    assert response.status_code == 200
    payload = response.json()["youtube_sync"]
    assert payload["auth_status"] == "connected"
    assert payload["sources"]["enabled"] == 1
    assert payload["queue"]["depth"] == 2
    assert payload["quota"]["budget"] == 10000


def test_status_slice_uses_accepted_gate_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.knowledge_acquisition.sync_observability as observed

    context = object()
    captured = {}
    monkeypatch.setattr(observed, "resolve_active_vault_context", lambda: context)

    def collect(**kwargs):
        captured["vault_context"] = kwargs.get("vault_context")
        return {
            "status": "connected",
            "ok": True,
            "reason_code": None,
            "reason_codes": [],
            "enabled": True,
            "runner_enabled": True,
            "runner_offline": False,
            "auth": {"status": "connected", "reason_code": None},
            "auth_status": "connected",
            "auth_reason_code": None,
            "token_store_key_present": True,
            "sources": {"total": 1, "enabled": 1, "degraded": 0, "next_due_at": None},
            "queue": {"depth": 0, "pending": 0, "in_progress": 0, "dead_letters": 0},
            "quota": {"spent_today": 0, "budget": 10000, "remaining": 10000, "exhausted": False, "available": True},
            "suggested_actions": [],
        }

    monkeypatch.setattr(observed, "collect_youtube_sync_status", collect)

    response = TestClient(app).get("/api/status")

    assert response.status_code == 200
    assert captured["vault_context"] is context
    youtube_sync = response.json()["youtube_sync"]
    assert youtube_sync["enabled"] is True
    assert youtube_sync["runner_enabled"] is True
    assert youtube_sync["status"] == "connected"


class _Unreadable:
    def list_all(self):
        raise RuntimeError("postgresql://user:SECRET-SENTINEL@db/app")

    def status(self, budget):
        raise RuntimeError("SECRET-SENTINEL")


def test_shared_projection_is_read_only_and_reports_unavailable_components(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import app.knowledge_acquisition.acquisition_requests as requests_module
    import app.knowledge_acquisition.source_registry as registry_module
    import app.knowledge_acquisition.sync_observability as observed
    import app.knowledge_acquisition.youtube_account_binding as account_module
    import app.knowledge_acquisition.youtube_api_client as quota_module
    import app.knowledge_acquisition.youtube_token_store as token_module
    import app.vault.manager as manager_module
    from app.instance.vault_registry import AppLocalSettings, AppLocalSettingsStore, KnownVaultRef

    # Vault selection: absent settings are not created, and a persisted
    # last-active vault is classified write-free without being selected.
    settings_path = tmp_path / "app-local.md"
    manager = manager_module.VaultManager(app_local_store=AppLocalSettingsStore(path=settings_path))

    def refuse_select(*args, **kwargs):
        raise AssertionError("status must not select or rebind a vault")

    monkeypatch.setattr(manager, "select_vault", refuse_select)
    monkeypatch.setattr(manager, "load_last_active", refuse_select)
    monkeypatch.setattr(manager_module, "get_vault_manager", lambda: manager)

    assert observed.resolve_active_vault_context() is None
    assert not settings_path.exists()

    vault = tmp_path / "vault"
    vault.mkdir()
    AppLocalSettingsStore(path=settings_path).save(
        AppLocalSettings(
            app_install_id="app-test",
            last_active_vault_ref="v1",
            known_vaults={"v1": KnownVaultRef(ref="v1", path=str(vault))},
        )
    )
    context = observed.resolve_active_vault_context()
    assert context is not None and context.status == "uninitialized"
    assert manager.context.status == "none"
    assert list(vault.iterdir()) == []

    # Every collaborator is constructed read-only; one that cannot be read is
    # reported, never projected as empty/healthy.
    constructed: dict[str, object] = {}

    def spy(name, result):
        def build(*args, **kwargs):
            constructed[name] = kwargs.get("read_only", name == "sources")
            return result

        return build

    monkeypatch.setattr(registry_module.SourceRegistry, "for_runtime_read_only", spy("sources", _Unreadable()))
    monkeypatch.setattr(
        registry_module.SourceRegistry,
        "for_runtime",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("bootstrapping registry")),
    )
    monkeypatch.setattr(requests_module.AcquisitionRequests, "for_runtime", spy("queue", _Unreadable()))
    monkeypatch.setattr(account_module.AccountBindingStore, "for_runtime", spy("accounts", _Unreadable()))
    monkeypatch.setattr(quota_module.YouTubeQuotaStore, "for_runtime", spy("quota", _Unreadable()))
    monkeypatch.setattr(token_module, "YouTubeTokenStore", spy("tokens", object()))
    monkeypatch.setattr(
        observed,
        "_health_contract_projection",
        lambda: {
            "dead_lettered_count": None,
            "oldest_undelivered_age_seconds": None,
            "dead_letter_status": "unavailable",
        },
    )
    monkeypatch.setattr(
        observed, "_DEFAULT_GATES", {"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True}
    )

    payload = observed.read_youtube_sync_status()

    assert constructed == {"sources": True, "queue": True, "accounts": True, "quota": True, "tokens": True}
    assert payload["status"] != "connected" and payload["ok"] is False
    assert {
        "sources_unavailable",
        "queue_unavailable",
        "auth_unavailable",
        "quota_unavailable",
        "dead_letters_unavailable",
    } <= set(payload["reason_codes"])
    assert "SECRET-SENTINEL" not in str(payload)

    response = TestClient(app).get("/api/status")
    assert response.status_code == 200
    youtube_sync = response.json()["youtube_sync"]
    assert "sources_unavailable" in youtube_sync["reason_codes"]
    assert "SECRET-SENTINEL" not in response.text
