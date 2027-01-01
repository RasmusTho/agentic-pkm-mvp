"""A stored capture is acknowledged without waiting for a slow question check (#7202)."""

from __future__ import annotations

import inspect
import json
import threading
import time
from pathlib import Path

import pytest
from companion_ui.workspace.workspace_http_client import WorkspaceHttpClient

import app.api.routes.vault_resolution as resolution
from app.api.compatibility_mutation import issue_compatibility_precondition
from app.api.routes import capture
from app.instance.binding_effect_lease import BindingEffectLeaseManager
from app.instance.settings_rebind import _install_dormant_settings_rebind
from app.vault.app_local import AppLocalSettingsStore
from app.vault.manager import VaultManager
from tests._mvr03_principal_harness import principal_store
from tests.api.test_multi_vault_governed_writes import setup_capture
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

QUESTION = "Jag undrar om solceller lönar sig"
TIME_LIMIT = 0.2
#: How long the stuck model blocks when nothing releases it. It only has to be much longer
#: than the limit, and it keeps a capture that waits for the model from hanging the suite.
STUCK_SECONDS = 10.0


class StuckModel:
    """The provider client at the real model seam: answers only after ``release``."""

    def __init__(self) -> None:
        self.answer = threading.Event()
        self.threads: list[threading.Thread] = []

    def chat(self, *_: object, **__: object) -> str:
        self.threads.append(threading.current_thread())
        self.answer.wait(STUCK_SECONDS)
        return json.dumps({"intent_class": "question_registration", "extracted_text": QUESTION})

    def release(self) -> None:
        self.answer.set()
        for thread in self.threads:
            if thread is not threading.current_thread():
                thread.join(STUCK_SECONDS)


class Captures:
    """Posts captures through the two paths the browser uses."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        real_offer = capture._offer_question_registration_proposal
        self.runtime, self.vault, _, self.client, self.scoped_headers = setup_capture(
            tmp_path, monkeypatch
        )
        # The whole optional pass is real. Only the model's answer is controlled.
        monkeypatch.setattr(capture, "_offer_question_registration_proposal", real_offer)
        self.outbox = tmp_path / "outbox.jsonl"
        self.legacy_settings = tmp_path / "legacy-local.md"
        self.monkeypatch = monkeypatch

    def post(self, path: str, text: str = QUESTION):
        body = {"text": text}
        if path == "scoped":
            headers = self.scoped_headers
            body["target_binding_id"] = self.vault.vault_binding_id
        else:
            _install_dormant_settings_rebind(
                self.runtime.registry, binding_id=self.vault.vault_binding_id,
                _capability=STORAGE_MUTATION_CAPABILITY,
            )
            manager = VaultManager(app_local_store=AppLocalSettingsStore(self.legacy_settings))
            self.monkeypatch.setattr(resolution, "get_vault_manager", lambda: manager)
            self.monkeypatch.setenv("WATCHER_ENABLE", "0")
            manager.select_vault(Path(self.vault.path), remember=False)
            headers = {
                "X-Compatibility-Write-Precondition": issue_compatibility_precondition(
                    binding_id=self.vault.vault_binding_id,
                    principal_id=principal_store(self.runtime).require().local_operator_role_id,
                    registry=self.runtime.registry,
                )
            }
        response = self.client.post(
            f"/api/companion/capture/{path}", headers=headers, json=body
        )
        assert response.status_code == 200, response.text
        return response.json()

    def note(self) -> str:
        return Path(self.vault.path, "Inbox/inbox.md").read_text(encoding="utf-8")

    def open_write_windows(self) -> int:
        return BindingEffectLeaseManager.for_runtime(
            registry_store=self.runtime.registry,
            ownership_root=self.runtime.ledger.root,
            state_root=self.runtime.layout.root / "binding-effect-leases",
        ).observe(self.vault.vault_binding_id).shared_count


@pytest.fixture
def captures(tmp_path, monkeypatch):
    monkeypatch.setattr(
        capture, "QUESTION_CHECK_TIME_LIMIT_SECONDS", TIME_LIMIT, raising=False
    )
    return Captures(tmp_path, monkeypatch)


@pytest.fixture
def stuck_model(monkeypatch):
    model = StuckModel()
    monkeypatch.setattr("app.components.llm.fabric.get_chat_client", lambda *_, **__: model)
    yield model
    model.release()


@pytest.mark.parametrize("path", ["compatibility", "scoped"])
def test_capture_is_acknowledged_while_the_model_never_answers(
    captures, stuck_model, caplog, path
):
    started = time.monotonic()
    acknowledged = captures.post(path)
    waited = time.monotonic() - started

    assert waited < STUCK_SECONDS, "the acknowledgement waited for the model"
    assert [thread.is_alive() for thread in stuck_model.threads] == [True]
    assert acknowledged["outcome"] == "written"
    assert acknowledged["registration_state"] == "degraded"
    assert acknowledged["registration_proposal_id"] is None
    assert captures.open_write_windows() == 0

    assert captures.note().count(QUESTION) == 1
    events = [json.loads(line) for line in captures.outbox.read_text().splitlines()]
    assert [
        event["payload"]["authority_receipt_id"]
        for event in events
        if event.get("event") == "capture.inbox.appended"
    ] == [acknowledged["governed_write"]["authority_receipt"]["receipt_id"]]
    assert any(
        record.levelname == "WARNING"
        and "exceeded its time limit" in record.getMessage()
        and acknowledged["trace_id"] in record.getMessage()
        for record in caplog.records
    )


def test_late_model_answer_never_writes_a_proposal(captures, stuck_model):
    captures.post("scoped")
    stored = captures.note()

    stuck_model.release()

    assert [thread.is_alive() for thread in stuck_model.threads] == [False]
    assert captures.note() == stored
    assert "Registrera stående fråga" not in stored


def test_stuck_model_gets_one_request_and_recovers(captures, stuck_model):
    captures.post("scoped")
    second = captures.post("scoped", "Handla mjölk")

    assert len(stuck_model.threads) == 1, "a stuck model must not get a request per capture"
    assert second["outcome"] == "written"
    assert second["registration_state"] == "degraded"
    assert "Handla mjölk" in captures.note()

    stuck_model.release()
    # The model answers at once from here, so give a busy test machine the time it needs.
    captures.monkeypatch.setattr(
        capture, "QUESTION_CHECK_TIME_LIMIT_SECONDS", STUCK_SECONDS
    )
    third = captures.post("scoped", "Ring tandläkaren")

    assert third["registration_state"] == "proposal_pending"
    assert captures.note().count("Registrera stående fråga") == 1


def test_time_limit_is_shorter_than_every_gateway_budget():
    """The production gateway gives a capture the client default, the smallest budget."""
    smallest = inspect.signature(WorkspaceHttpClient).parameters["timeout"].default
    assert 0 < capture.QUESTION_CHECK_TIME_LIMIT_SECONDS <= smallest / 2
