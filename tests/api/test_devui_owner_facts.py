"""Production DevUI readers consume authenticated source outcome readback."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.builderops.control_plane.client import BuilderOpsControlPlaneClient
from app.builderops.devui_focus import compose_focus_view
from app.builderops.devui_focus_inputs import read_focus_inputs
from app.builderops.devui_overview import compose_overview_view
from app.builderops.devui_overview_inputs import bind_visual_focus_targets, derive_overview_inputs
from app.builderops.devui_owner_facts import owner_fact_trust, read_owner_fact_transport
from app.builderops.control_plane import service as control_service
from app.builderops import devui_sources
from tests.builderops import inquiry_operation_fixture
from tests.builderops.control_plane.conftest import control_plane_store  # noqa: F401
from tests.builderops.test_owner_fact_producers import REPO, SUBJECT, owner_writer  # noqa: F401
from tests.builderops.test_devui_overview import _composition

pytestmark = pytest.mark.pg


def _overview() -> tuple[dict[str, Any], str]:
    """Compose Overview as the managed DevUI does; only the unrelated planes are fixed."""
    snapshot = copy.deepcopy(_composition())
    owner_facts = read_owner_fact_transport()
    snapshot["providers"]["owner_facts"] = owner_fact_trust(owner_facts, snapshot["captured_at"])
    view = compose_overview_view(composition=snapshot, candidates=bind_visual_focus_targets(derive_overview_inputs(
        work_provider=snapshot["providers"].get("work"),
        receipt_provider=snapshot["providers"].get("vm102_evidence"),
        owner_fact_provider=owner_facts)))
    return view, json.dumps(view, separators=(",", ":"), ensure_ascii=False)


def _focus(issue: dict[str, Any]) -> tuple[dict[str, Any], str]:
    view = compose_focus_view(**read_focus_inputs(SUBJECT, repository=REPO, issue_reader=lambda repo, number: issue))
    return view, json.dumps(view, separators=(",", ":"), ensure_ascii=False)


def test_production_reads_use_source_facts_without_label_or_model_inference(owner_writer, monkeypatch):  # noqa: F811
    w = owner_writer
    trial = w.submit(w.request(), "trial").json()["receipt"]["id"]
    accepted = w.submit(w.request("owner_acceptance", "accepted", trial_receipt_ref=trial), "acceptance").json()["receipt"]
    original_init = BuilderOpsControlPlaneClient.__init__
    def local_transport(self, config, **kwargs):
        original_init(self, config, http_client=w.client, max_retries=0)
    monkeypatch.setattr(BuilderOpsControlPlaneClient, "__init__", local_transport)
    monkeypatch.setenv("BUILDEROPS_API_URL", "https://testserver")
    monkeypatch.setenv("BUILDEROPS_API_TOKEN", "owner-test-only-key")
    monkeypatch.setenv("DEVUI_REPOSITORY", REPO)
    monkeypatch.setenv("DEVUI_BUILDEROPS_AUTHORITY_EPOCH", str(w.authority_epoch))
    _, overview_text = _overview()
    assert accepted["hash"] in overview_text
    assert '"outcome":"accepted"' in overview_text
    assert "owner_trial" in overview_text
    issue = {"number": 5404, "title": "Source subject", "body": "## Context\nDeclared only.\n\n## Acceptance Criteria\n- [ ] Exact source only. Verify: owner source\n",
             "state": "open", "updated_at": w.binding()["observed_at"],
             "html_url": "https://github.com/example/fixture/issues/5404",
             "labels": [{"name": "agent:needs-human"}]}
    focus, focus_text = _focus(issue)
    assert accepted["hash"] in focus_text
    assert "Owner decision: accepted" in focus_text
    assert focus["next_legal_step"]["legality"] == "unavailable"
    # Publish a real source-validated inquiry ask through the existing action
    # boundary. The finite graph fakes only host/provider I/O; no inquiry starts.
    monkeypatch.setattr(inquiry_operation_fixture, "REPOSITORY", REPO)
    graph_root = w.root / "ask-graph"
    graph_root.mkdir()
    graph = inquiry_operation_fixture.InquiryGraph(graph_root, monkeypatch)
    graph.store = w.store
    graph.credentials["credentials"][0]["scopes"].extend(["records:write", "receipts:read"])
    graph.credentials["credentials"].append({**w.credentials[0], "id": "outcome-owner"})
    graph.write_credentials()
    graph.http = TestClient(control_service.production_app())
    monkeypatch.setenv("DEVUI_GITHUB_ENABLED", "true")
    monkeypatch.setenv("GH_CONFIG_DIR", str(graph_root))
    monkeypatch.setattr(devui_sources.cockpit_github_plane, "_run_gh", lambda args: copy.deepcopy(issue))
    preview = graph.preview(issue=issue)
    published = graph.http.post("/v1/records", headers={**graph.headers(), "X-BuilderOps-Authority-Epoch": str(w.authority_epoch)},
        json={"record_type": "BuilderOpsReceipt", "owner_ask": {"proposal": preview["proposal"], "material": preview["material"]}})
    assert published.status_code == 200, published.text
    assert published.json()["action_effects"] == [] and graph.launches == 0
    monkeypatch.setattr(BuilderOpsControlPlaneClient, "__init__", lambda self, config, **kwargs: original_init(self, config, http_client=graph.http, max_retries=0))
    monkeypatch.setenv("BUILDEROPS_API_TOKEN", "owner-fixture")
    asks, asks_text = _overview()
    assert len(asks["needs_you"]) == 1, asks_text
    assert preview["proposal"]["proposal_hash"] in asks_text
    assert "Canonical owner ask: Start or Hold" in asks_text
    config = devui_sources.load_source_configuration({"DEVUI_REPOSITORY": REPO, "DEVUI_GITHUB_ENABLED": "true", "GH_CONFIG_DIR": str(graph_root),
        "BUILDEROPS_API_URL": "http://127.0.0.1:8131", "BUILDEROPS_API_TOKEN": "owner-fixture", "DEVUI_BUILDEROPS_AUTHORITY_EPOCH": str(w.authority_epoch)},
        candidate_root=graph_root / "candidate", source_sha="1" * 40)
    managed = devui_sources.read_managed_focus(config, SUBJECT)
    assert any("Canonical owner ask" in row["claim"] for row in managed["evidence"])
    assert any(accepted["hash"] == row["source_ref"]["version"] for row in managed["evidence"])
    profile_path = w.root / "devui-runtime-prerequisites.json"
    profile_bytes = profile_path.read_bytes()
    profile_path.unlink()
    partial, partial_text = _overview()
    assert len(partial["needs_you"]) == 1, partial_text
    assert "owner_outcomes_source_unavailable" in partial_text
    assert '"outcome":"accepted"' not in partial_text
    partial_focus = devui_sources.read_managed_focus(config, SUBJECT)
    assert any(row["kind"] == "owner_facts_unavailable" for row in partial_focus["limitations"])
    profile_path.write_bytes(profile_bytes)
    issue["updated_at"] = datetime.now(timezone.utc).isoformat()
    stale_ask, stale_ask_text = _overview()
    assert stale_ask["needs_you"] == []
    assert '"outcome":"accepted"' in stale_ask_text
    assert graph.launches == 0
    w.profile["version"] = "2"
    w.write_sources()
    _, changed_text = _overview()
    assert '"outcome":"accepted"' not in changed_text
    (w.root / "devui-runtime-prerequisites.json").unlink()
    _, unavailable_text = _focus(issue)
    assert "owner_facts_unavailable" in unavailable_text
    assert "Owner decision: accepted" not in unavailable_text
    _, unavailable_overview_text = _overview()
    assert "owner_facts_source_unavailable" in unavailable_overview_text
