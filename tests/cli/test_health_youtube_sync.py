from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.cli.health import _check_youtube_sync
from app.knowledge_acquisition.sync_observability import collect_youtube_sync_status

pytestmark = pytest.mark.not_pg


class _State:
    def __init__(self, value):
        self.value = value

    def get(self, key):
        return self.value if key == "last_tick" else None


class _TokenStore:
    def has_record(self, binding_id):
        return binding_id == "binding-1"

    def get(self, binding_id):
        return SimpleNamespace(provider_channel_id="channel-1")


class _AccountStore:
    def list_all(self):
        return (SimpleNamespace(account_binding_id="binding-1", state="degraded", reason_code="auth_revoked"),)


class _Quota:
    def status(self, budget):
        return {"spent_today": budget, "budget": budget, "exhausted": True}


class _HealthyAccountStore:
    binding = SimpleNamespace(
        account_binding_id="binding-1",
        state="connected",
        reason_code=None,
        provider_channel_id="channel-1",
        scopes=(),
    )

    def list_all(self):
        return (self.binding,)

    def get(self, binding_id):
        return self.binding


class _HealthyQuota:
    def status(self, budget):
        return {"spent_today": 0, "budget": budget, "exhausted": False}


def _source(reason_code=None):
    return SimpleNamespace(
        binding_id="source-1",
        account_binding_id="binding-1",
        collection_kind="inbox_playlist",
        collection_ref="PLfixture",
        enabled=True,
        poll_interval_seconds=180,
        last_attempt_at=None,
        last_success_at=None,
        last_error={"reason_code": reason_code, "at": "2026-10-15T00:00:00+00:00"} if reason_code else None,
        cursor={},
    )


class _Registry:
    def __init__(self, rows):
        self.rows = tuple(rows)

    def list_all(self):
        return self.rows


class _Requests:
    def list_all(self):
        return (
            SimpleNamespace(status="pending", requested_at="2026-10-15T00:00:00+00:00"),
            SimpleNamespace(status="dead_lettered", requested_at="2026-10-15T00:00:01+00:00"),
        )


class _RequestsEmpty:
    def list_all(self):
        return ()


def test_doctor_check_reason_codes_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.knowledge_acquisition.sync_observability as observed

    monkeypatch.setattr(observed, "_DEFAULT_GATES", {"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True})
    monkeypatch.setenv("YOUTUBE_TOKEN_STORE_KEY", "00" * 32)
    payload = collect_youtube_sync_status(
        now=datetime(2026, 10, 15, 1, tzinfo=timezone.utc),
        source_registry=_Registry((_source("auth_revoked"),)),
        request_store=_Requests(),
        account_store=_AccountStore(),
        token_store=_TokenStore(),
        quota_store=_Quota(),
        sync_state=_State({"at": "2026-10-15T00:00:00+00:00"}),
        gates={"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True},
    )
    monkeypatch.setattr(observed, "collect_youtube_sync_status", lambda **_: payload)
    result = _check_youtube_sync()
    reasons = set(result["data"]["reason_codes"])
    assert {"auth_revoked", "quota_exhausted", "runner_offline", "dead_letters_present"} <= reasons
    assert "00" * 32 not in str(result)
    assert result["ok"] is False


def test_global_dead_letter_pass_does_not_degrade_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.knowledge_acquisition.sync_observability as observed

    now = datetime(2026, 10, 15, 1, tzinfo=timezone.utc)
    monkeypatch.setenv("YOUTUBE_TOKEN_STORE_KEY", "00" * 32)
    monkeypatch.setattr(
        observed,
        "_health_contract_projection",
        lambda: {
            "dead_lettered_count": 9,
            "oldest_undelivered_age_seconds": 0.0,
            "dead_letter_status": "pass",
        },
    )
    result = collect_youtube_sync_status(
        now=now,
        source_registry=_Registry(()),
        request_store=_RequestsEmpty(),
        account_store=_HealthyAccountStore(),
        token_store=_TokenStore(),
        quota_store=_HealthyQuota(),
        sync_state=_State({"at": now.isoformat()}),
        gates={"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True},
    )

    assert result["status"] == "connected"
    assert result["reason_codes"] == []
    assert result["health_contract"]["dead_letter_status"] == "pass"


def test_authenticated_intentionally_paused_is_informational(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.knowledge_acquisition.sync_observability as observed

    monkeypatch.setattr(
        observed,
        "collect_youtube_sync_status",
        lambda **_: {
            "status": "paused",
            "ok": False,
            "reason_code": "paused",
            "reason_codes": ["paused"],
            "auth": {"status": "connected", "reason_code": None},
            "suggested_actions": [],
        },
    )

    result = _check_youtube_sync()

    assert result["ok"] is True
    assert result["data"]["status"] == "paused"
    assert result["data"]["reason_codes"] == ["paused"]


def test_doctor_resolves_accepted_gates_from_active_context(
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
            "enabled": True,
            "runner_enabled": True,
            "reason_code": None,
            "reason_codes": [],
            "suggested_actions": [],
        }

    monkeypatch.setattr(observed, "collect_youtube_sync_status", collect)

    result = _check_youtube_sync()

    assert captured["vault_context"] is context
    assert result["ok"] is True
    assert result["data"]["enabled"] is True


def test_resolve_active_vault_context_classifies_last_active_without_selecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gates still see the persisted vault, but the read never binds it (#6605)."""

    import app.knowledge_acquisition.sync_observability as observed
    import app.vault.manager as vault_manager

    classified = SimpleNamespace(status="selected")
    known = SimpleNamespace(path="/vaults/main")

    class Store:
        def load_if_present(self):
            return SimpleNamespace(last_active_vault_ref="main", known_vaults={"main": known})

    class Manager:
        def __init__(self) -> None:
            self.context = SimpleNamespace(status="none")
            self.app_local_store = Store()
            self.validated = []

        def validate_vault(self, path, *, heal_identity=True, require_persisted_identity=False):
            self.validated.append((str(path), heal_identity, require_persisted_identity))
            return classified

        def load_last_active(self):
            raise AssertionError("status must not select the last-active vault")

        select_vault = load_last_active

    manager = Manager()
    monkeypatch.setattr(vault_manager, "get_vault_manager", lambda: manager)

    assert observed.resolve_active_vault_context() is classified
    assert manager.validated == [("/vaults/main", False, True)]
    assert manager.context.status == "none"

    bound = SimpleNamespace(status="selected")
    manager.context = bound
    assert observed.resolve_active_vault_context() is bound
    assert len(manager.validated) == 1


def test_accepted_gates_use_the_selected_vault_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import app.events.outbox as outbox
    import app.knowledge_acquisition.sync_observability as observed
    from app.vault.settings_service import SettingsService

    context = SimpleNamespace(status="selected", active_vault_id="v", local_instance_id="l")
    receipts = tmp_path / "outbox.jsonl"
    receipts.touch()
    monkeypatch.setattr(outbox, "default_outbox_path", lambda: receipts)

    def accepted(_service, received_context):
        assert received_context is context
        return {
            "youtubeSync.enabled": SimpleNamespace(value=True),
            "youtubeSync.runnerEnabled": SimpleNamespace(value=True),
        }

    monkeypatch.setattr(SettingsService, "resolve_accepted_runtime_gating", accepted)

    gates = observed._accepted_gates(context)

    assert gates is not None
    assert gates["youtubeSync.enabled"] is True
    assert gates["youtubeSync.runnerEnabled"] is True


def test_stale_runner_never_reads_up_to_date() -> None:
    now = datetime(2026, 10, 15, 1, tzinfo=timezone.utc)
    result = collect_youtube_sync_status(
        now=now,
        source_registry=_Registry((_source(),)),
        request_store=_Requests(),
        account_store=_AccountStore(),
        token_store=_TokenStore(),
        quota_store=_Quota(),
        sync_state=_State({"at": (now - timedelta(seconds=601)).isoformat()}),
        runner_stale_seconds=600,
        gates={"youtubeSync.enabled": True, "youtubeSync.runnerEnabled": True},
    )
    assert result["runner_offline"] is True
    assert result["status"] == "offline"
    assert result["reason_code"] == "auth_revoked"


def test_signals_ride_existing_health_contract() -> None:
    result = collect_youtube_sync_status(
        source_registry=_Registry((_source(),)),
        request_store=_Requests(),
        account_store=_AccountStore(),
        token_store=_TokenStore(),
        quota_store=_Quota(),
        sync_state=_State(None),
        gates={"youtubeSync.enabled": False, "youtubeSync.runnerEnabled": False},
    )
    assert result["queue"]["depth"] == 1
    assert result["queue"]["dead_letters"] == 1
    assert result["dead_letters"] == 1
