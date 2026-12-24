"""AUTOOPS-03 (#5332): discovery and read operations over owner-native seams.

Every test resolves its vault context through the real
``ActiveContextSelectionService.resolve_request_context`` seam against a
provisioned instance registry; nothing seeds an ambient vault selection.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.read_operation_owners import build_read_operation_adapter
from app.api.routes import active_context_selection as selection_routes
from app.instance.active_context_service import (
    ACTION_SELECTION_INSPECT,
    PERMISSION_SELECTION_READ,
    WRITE_CLASS_READ,
    ActiveContextSelectionService,
)
from app.instance.context_selection import ContextSelectionStore
from app.operations import OperationContext, OperationProvenance, OperationRequest, OperationStatus
from app.operations.read_operations import (
    DISCOVERY_OPERATION_ID,
    LIST_OPERATION_ID,
    READ_OPERATION_ID,
    READ_OWNERS,
    RELATED_OPERATION_ID,
    SEARCH_OPERATION_ID,

    RequestContextCarrier,
)
from app.retrieval.hybrid import get_store, reset_durable_rebuild_state
from tests._mvr03_principal_harness import provisioned_instance
from tests.api._vault_test_helpers import bind_selected_vault

ALPHA_ID = "8f6d2c1e-0000-4000-8000-00000000a1fa"
BETA_ID = "8f6d2c1e-0000-4000-8000-00000000be7a"
PROVENANCE = OperationProvenance(actor="operator", client="test-client", surface="direct")


@pytest.fixture(autouse=True)
def _isolated_globals(monkeypatch: pytest.MonkeyPatch):
    import app.vault.manager as vault_manager_module

    # The fixture seeds a synthetic cache, not the durable index. A retained
    # durable-generation lineage must not rebuild it from another test's store.
    reset_durable_rebuild_state()
    monkeypatch.setattr(vault_manager_module, "_GLOBAL_MANAGER", None)
    monkeypatch.setattr("app.retrieval.hybrid.embed_text", lambda text, language=None: [0.1, 0.1, 0.1])
    monkeypatch.setattr(
        "app.retrieval.hybrid.embed_docs", lambda texts: ([[0.1, 0.1, 0.1] for _ in texts], {})
    )
    yield
    get_store().set_documents([])
    reset_durable_rebuild_state()


@pytest.fixture()
def bound(tmp_path, monkeypatch):
    runtime, first, _extra, record = provisioned_instance(tmp_path, extra_roots=("two",))
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(runtime.layout.registry_path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(runtime.ledger.root))
    selection_routes.reset_selection_store_for_tests()
    root = Path(runtime.registry.lookup(first.vault_binding_id).path)  # type: ignore[union-attr]
    (root / "alpha.md").write_text(
        f"---\nuuid: {ALPHA_ID}\nkind: note\ntags: [parity]\n---\n# Alpha\nMCP parity notes.\n",
        encoding="utf-8",
    )
    (root / "beta.md").write_text(
        f"---\nuuid: {BETA_ID}\nkind: note\ntags: [parity]\n---\n# Beta\nSee [[alpha]].\n",
        encoding="utf-8",
    )
    service = ActiveContextSelectionService(
        registry_store=runtime.registry,
        principal_record=record,
        selection_store=ContextSelectionStore(),
    )
    derived = service.derive("trusted_loopback")
    bearer, _ = service.create(derived=derived, binding_ids=[first.vault_binding_id])
    carrier = RequestContextCarrier(service, derived, bearer)
    context = carrier.resolve()
    get_store().set_documents(
        [
            {
                "doc_id": ALPHA_ID,
                "text": "MCP parity notes",
                "payload": {
                    "title": "Alpha",
                    "note_path": "alpha.md",
                    "domain": context.scope,
                    "vault_binding_id": first.vault_binding_id,
                },
            }
        ]
    )
    adapter = build_read_operation_adapter(runtime.registry)
    return adapter, carrier, context, root, first


def _request(operation_id: str, context, *, generation=None, **kwargs) -> OperationRequest:
    return OperationRequest(
        operation_id,
        f"req-{operation_id}",
        OperationContext(
            context.context_id,
            str(context.generation) if generation is None else generation,
        ),
        provenance=PROVENANCE,
        **kwargs,
    )


_TARGET = ({"artifact_id": ALPHA_ID},)


def _all_requests(context) -> dict[str, OperationRequest]:
    return {
        LIST_OPERATION_ID: _request(LIST_OPERATION_ID, context),
        READ_OPERATION_ID: _request(READ_OPERATION_ID, context, targets=_TARGET),
        SEARCH_OPERATION_ID: _request(SEARCH_OPERATION_ID, context, arguments={"query": "MCP parity"}),
        RELATED_OPERATION_ID: _request(RELATED_OPERATION_ID, context, targets=_TARGET),
    }


def test_list_matches_vault_browser_contract(bound, monkeypatch) -> None:
    """The HTTP browser and direct owner share identity, paging and partial reads."""

    adapter, carrier, context, root, _first = bound
    unreadable = root / "unreadable.md"
    unreadable.write_text(
        "---\nuuid: unreadable-id\nkind: note\n---\nPrivate body.\n",
        encoding="utf-8",
    )
    original_read_text = Path.read_text

    def failing_read(candidate, *args, **kwargs):
        if candidate == unreadable:
            raise PermissionError(13, "private failure detail", str(candidate))
        return original_read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read)
    outcome = adapter.invoke(
        _request(LIST_OPERATION_ID, context, arguments={"limit": 1}), carrier
    )
    assert outcome.status is OperationStatus.DEGRADED_READ
    assert outcome.extensions["read_state"] == "partial"
    assert outcome.extensions["freshness"]["listing"]["has_next"] is True
    assert outcome.extensions["freshness"]["listing"]["total_filtered_notes"] == 2

    bind_selected_vault(monkeypatch, root)
    browser = TestClient(app).get(
        "/api/companion/vault-browser",
        params={"limit": 1},
    )
    assert browser.status_code == 200
    browser_data = browser.json()
    assert browser_data["state"] == "partial"
    assert browser_data["unreadable_notes"] == 1
    assert browser_data["identity_available"] is True
    assert [item.payload["current_locator"] for item in outcome.items] == [
        note["note_path"] for note in browser_data["notes"]
    ]
    assert [item.resource_id for item in outcome.items] == [
        note["uuid"] for note in browser_data["notes"]
    ]
    assert "Private body" not in browser.text
    assert "unreadable.md" not in browser.text


def test_list_paginates_multiple_selected_roots_without_skipping(tmp_path, monkeypatch) -> None:
    runtime, first, extra, record = provisioned_instance(tmp_path, extra_roots=("two",))
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(runtime.layout.registry_path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(runtime.ledger.root))
    selection_routes.reset_selection_store_for_tests()
    first_root = Path(first.path)
    second = extra[0]
    second_root = Path(second.path)
    for root, relative in (
        (first_root, "a.md"),
        (first_root, "b.md"),
        (second_root, "y.md"),
        (second_root, "z.md"),
    ):
        (root / relative).write_text(f"# {relative}\n", encoding="utf-8")

    service = ActiveContextSelectionService(
        registry_store=runtime.registry,
        principal_record=record,
        selection_store=ContextSelectionStore(),
    )
    derived = service.derive("trusted_loopback")
    bearer, _ = service.create(
        derived=derived, binding_ids=[first.vault_binding_id, second.vault_binding_id]
    )
    carrier = RequestContextCarrier(service, derived, bearer)
    context = carrier.resolve()
    adapter = build_read_operation_adapter(runtime.registry)

    rows: list[tuple[str | None, str]] = []
    cursor = None
    while True:
        arguments = {"limit": 1}
        if cursor is not None:
            arguments["cursor"] = cursor
        outcome = adapter.invoke(
            _request(LIST_OPERATION_ID, context, arguments=arguments), carrier
        )
        assert outcome.status is OperationStatus.SUCCEEDED
        rows.extend(
            (
                item.payload["vault_context"]["vault_binding_id"],
                item.payload["current_locator"],
            )
            for item in outcome.items
        )
        listing = outcome.extensions["freshness"]["listing"]
        cursor = listing["next_cursor"]
        if not listing["has_next"]:
            break

    assert rows == [
        (first.vault_binding_id, "a.md"),
        (first.vault_binding_id, "b.md"),
        (second.vault_binding_id, "y.md"),
        (second.vault_binding_id, "z.md"),
    ]


def test_read_operations_delegate_to_canonical_production_services(bound, monkeypatch) -> None:
    adapter, carrier, context, root, _first = bound
    import app.api.read_operation_owners as owners
    import app.retrieval.capability as capability

    calls: list[tuple[str, object]] = []

    def spy(module, name, label, pick):
        original = getattr(module, name)

        def wrapper(*args, **kwargs):
            calls.append((label, pick(*args, **kwargs)))
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)

    spy(owners, "list_notes", "list", lambda vault_root, **_: Path(vault_root))
    spy(owners, "_resolve_note_path", "read", lambda locator, vault_root: (locator, Path(vault_root)))
    spy(capability, "retrieve", "search", lambda request: request.active_context)
    spy(owners, "_rank_related_notes", "related", lambda target, notes, **_: target["artifact_uuid"])
    seam_calls: list[dict] = []
    original_seam = ActiveContextSelectionService.resolve_request_context

    def seam(self, **kwargs):
        seam_calls.append(kwargs)
        return original_seam(self, **kwargs)

    monkeypatch.setattr(ActiveContextSelectionService, "resolve_request_context", seam)

    for operation_id, request in _all_requests(context).items():
        outcome = adapter.invoke(request, carrier)
        assert outcome.status is OperationStatus.SUCCEEDED, (operation_id, outcome.extensions)
        assert outcome.extensions["read_owner"] == READ_OWNERS[operation_id]
        assert outcome.items, operation_id

    resolved_root = root.resolve()
    assert calls == [
        ("list", resolved_root),
        ("read", ("alpha.md", resolved_root)),
        ("search", context),
        ("related", ALPHA_ID),
    ]
    # Vault context is resolved only by the owner-native request seam, as a read.
    assert len(seam_calls) == 4
    assert all(
        call["session_bearer"] == carrier.session_bearer
        and call["action"] == ACTION_SELECTION_INSPECT
        and call["write_class"] == WRITE_CLASS_READ
        and call["required_permission"] == PERMISSION_SELECTION_READ
        for call in seam_calls
    )
    discovery = adapter.invoke(_request(DISCOVERY_OPERATION_ID, context), None)
    assert discovery.status is OperationStatus.SUCCEEDED
    assert {item.resource_id for item in discovery.items} == {*READ_OWNERS, DISCOVERY_OPERATION_ID}


def test_read_results_preserve_identity_context_provenance_and_freshness(bound) -> None:
    adapter, carrier, context, _root, first = bound
    outcomes = {
        operation_id: adapter.invoke(request, carrier)
        for operation_id, request in _all_requests(context).items()
    }
    expected_context = {
        "context_id": context.context_id,
        "context_generation": context.generation,
        "vault_binding_id": first.vault_binding_id,
        "vault_id": context.source_bindings[0].vault_id,
    }
    for operation_id, outcome in outcomes.items():
        assert outcome.status is OperationStatus.SUCCEEDED, operation_id
        assert outcome.request_id == f"req-{operation_id}"
        assert outcome.provenance == PROVENANCE
        assert outcome.context.vault_generation == str(context.generation)
        assert outcome.extensions["resolved_context"]["generation"] == context.generation
        assert outcome.extensions["freshness"]["context_generation"] == context.generation
        for item in outcome.items:
            payload = item.payload
            assert item.resource_id == payload["stable_id"]
            assert payload["identity_state"] == "stable"
            assert payload["vault_context"] == expected_context
            assert payload["provenance"]["owner"] == READ_OWNERS[operation_id]
            assert payload["freshness"]["state"]
            assert not os.path.isabs(payload["current_locator"])

    listed = {item.resource_id: item.payload["current_locator"] for item in outcomes[LIST_OPERATION_ID].items}
    assert listed == {ALPHA_ID: "alpha.md", BETA_ID: "beta.md"}
    read_item = outcomes[READ_OPERATION_ID].items[0]
    assert (read_item.resource_id, read_item.payload["current_locator"]) == (ALPHA_ID, "alpha.md")
    assert read_item.resulting_version and "MCP parity" in read_item.payload["body"]
    assert outcomes[READ_OPERATION_ID].extensions["freshness"]["state"] == "source_read"
    search = outcomes[SEARCH_OPERATION_ID]
    assert [item.resource_id for item in search.items] == [ALPHA_ID]
    assert search.extensions["freshness"]["source"] == "retrieval.durable_index"
    assert search.extensions["freshness"]["indexed_documents_for_context"] == 1
    related = outcomes[RELATED_OPERATION_ID].items
    assert [item.resource_id for item in related] == [BETA_ID]
    assert related[0].payload["provenance"]["signals"]


def test_read_failures_are_typed_and_never_ambiguous_empty_success(bound, monkeypatch, tmp_path) -> None:
    adapter, carrier, context, _root, _first = bound
    search = _request(SEARCH_OPERATION_ID, context, arguments={"query": "MCP parity"})
    read = _request(READ_OPERATION_ID, context, targets=_TARGET)

    def state(outcome):
        return outcome.status, outcome.extensions["read_state"]

    # Missing context: no generation, no carrier, or no bearer.
    no_generation = OperationRequest(
        READ_OPERATION_ID, "r1", OperationContext(context.context_id), targets=_TARGET
    )
    assert state(adapter.invoke(no_generation, carrier)) == (OperationStatus.INVALID, "missing_context")
    assert state(adapter.invoke(read, None)) == (OperationStatus.INVALID, "missing_context")
    assert state(adapter.invoke(read, RequestContextCarrier(carrier.service, carrier.derived, None))) == (
        OperationStatus.INVALID, "missing_context")
    # An unknown bearer and a stale generation fail closed through the seam.
    assert state(adapter.invoke(read, RequestContextCarrier(carrier.service, carrier.derived, "unknown"))) == (
        OperationStatus.REJECTED, "context_unavailable")
    assert state(adapter.invoke(_request(READ_OPERATION_ID, context, generation="999", targets=_TARGET), carrier)) == (
        OperationStatus.CONFLICTED, "stale_context")

    # An empty index is a successful, empty answer; an index failure is a
    # distinct degraded outcome.
    get_store().set_documents([])
    empty = adapter.invoke(search, carrier)
    assert state(empty) == (OperationStatus.SUCCEEDED, "succeeded") and empty.items == ()
    import app.retrieval.capability as capability

    def broken(_request):
        raise RuntimeError("durable index unavailable")

    monkeypatch.setattr(capability, "retrieve", broken)
    assert state(adapter.invoke(search, carrier)) == (OperationStatus.DEGRADED_READ, "index_unavailable")

    # Inaccessible versus absent artifacts.
    locked = tmp_path / "locked.md"
    locked.write_text("secret", encoding="utf-8")
    locked.chmod(0)
    import app.api.read_operation_owners as owners

    monkeypatch.setattr(owners, "_resolve_note_path", lambda locator, vault_root: locked)
    try:
        assert state(adapter.invoke(read, carrier)) == (OperationStatus.REJECTED, "artifact_inaccessible")
    finally:
        locked.chmod(0o600)
    absent = _request(READ_OPERATION_ID, context, targets=({"artifact_id": "no-such-artifact"},))
    assert state(adapter.invoke(absent, carrier)) == (OperationStatus.NOT_FOUND, "artifact_not_found")
    # A locator is never accepted in place of stable identity.
    by_path = _request(READ_OPERATION_ID, context, targets=({"locator": "alpha.md"},))
    assert state(adapter.invoke(by_path, carrier)) == (OperationStatus.INVALID, "invalid_arguments")
    assert state(adapter.invoke(_request("artifact.unknown", context), carrier)) == (
        OperationStatus.NOT_SUPPORTED, "capability_unavailable")


def test_surface_independent_identity_and_relations(bound, monkeypatch) -> None:
    """Moved identity, related ranking, and partial scans share the owner seam."""

    adapter, carrier, context, root, _first = bound
    moved = root / "moved" / "alpha.md"
    moved.parent.mkdir()
    (root / "alpha.md").rename(moved)

    moved_read = adapter.invoke(_request(READ_OPERATION_ID, context, targets=_TARGET), carrier)
    assert moved_read.status is OperationStatus.SUCCEEDED
    assert moved_read.items[0].payload["current_locator"] == "moved/alpha.md"
    version = moved_read.items[0].resulting_version
    assert version

    related = adapter.invoke(_request(RELATED_OPERATION_ID, context, targets=_TARGET), carrier)
    assert related.status is OperationStatus.SUCCEEDED
    assert [item.resource_id for item in related.items] == [BETA_ID]
    assert related.items[0].payload["provenance"]["signals"]

    missing = adapter.invoke(
        _request(READ_OPERATION_ID, context, targets=({"artifact_id": "missing-id"},)), carrier
    )
    assert missing.status is OperationStatus.NOT_FOUND
    assert missing.extensions["read_state"] == "artifact_not_found"

    (root / "duplicate.md").write_text(
        f"---\nuuid: {ALPHA_ID}\nkind: note\n---\nDuplicate.\n",
        encoding="utf-8",
    )
    duplicate = adapter.invoke(_request(READ_OPERATION_ID, context, targets=_TARGET), carrier)
    assert duplicate.status is OperationStatus.CONFLICTED
    assert duplicate.extensions["read_state"] == "identity_conflict"
    (root / "duplicate.md").unlink()

    unreadable = root / "unreadable.md"
    unreadable.write_text("---\nuuid: unreadable-id\n---\nPrivate.\n", encoding="utf-8")
    original_read_text = Path.read_text

    def failing_read(candidate, *args, **kwargs):
        if candidate == unreadable:
            raise PermissionError(13, "private failure detail", str(candidate))
        return original_read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read)
    partial = adapter.invoke(
        _request(LIST_OPERATION_ID, context, arguments={"limit": 20}), carrier
    )
    assert partial.status is OperationStatus.DEGRADED_READ
    assert partial.extensions["read_state"] == "partial"
    bind_selected_vault(monkeypatch, root)
    browser = TestClient(app).get("/api/companion/vault-browser")
    assert browser.status_code == 200, browser.text
    assert browser.json()["state"] == "partial"
    assert browser.json()["unreadable_notes"] == 1
    assert version == moved_read.items[0].resulting_version

    bind_selected_vault(monkeypatch, root)
    browser_related = TestClient(app).get(
        "/api/companion/vault-related",
        params={"artifact_uuid": ALPHA_ID},
    )
    assert browser_related.status_code == 200, browser_related.text
    assert [item["artifact_uuid"] for item in browser_related.json()["results"]] == [BETA_ID]


def test_search_backend_substitution(bound, monkeypatch) -> None:
    """The operation consumer only consumes Retrieval's typed boundary.

    A cache-through backend with no ``all()`` method must not affect the
    consumer.  The same production owner is exercised across the distinct
    readiness states, including the scoped foreign-context refusal.
    """

    adapter, carrier, context, _root, first = bound
    import app.retrieval.capability as capability
    import app.retrieval.hybrid as hybrid
    from app.retrieval.capability import (
        RetrievalHit,
        RetrievalIndexReadiness,
        RetrievalResponse,
    )

    class NoAllBackend:
        def all(self):  # pragma: no cover - reaching this is the failure under test
            raise AssertionError("consumer reached the local hybrid store")

    monkeypatch.setattr(hybrid, "get_store", lambda: NoAllBackend())
    request = _request(SEARCH_OPERATION_ID, context, arguments={"query": "ordered"})

    def hit(artifact_id: str, title: str) -> RetrievalHit:
        return RetrievalHit(
            object_id=artifact_id,
            doc_id=artifact_id,
            text=title,
            score=0.5,
            snippet=title,
            source_ref=f"{title.lower()}.md",
            payload={
                "title": title,
                "note_path": f"{title.lower()}.md",
                "vault_binding_id": first.vault_binding_id,
            },
        )

    def response(request, readiness, hits=()):  # type: ignore[no-untyped-def]
        return RetrievalResponse(
            query=request.query,
            hits=list(hits),
            metadata={
                "provenance": {
                    "active_context": {"rejected_unbound_hits": 0},
                    "index_readiness": readiness.to_dict(),
                },
                "temporal_validity": {
                    "state": "fresh",
                    "is_fresh": True,
                    "is_stale": False,
                    "is_partial": False,
                    "is_unknown": False,
                },
            },
            index_readiness=readiness,
        )

    ready = RetrievalIndexReadiness("ready", indexed_documents_for_context=2, indexed_documents_total=2)
    monkeypatch.setattr(
        capability,
        "retrieve",
        lambda req: response(req, ready, (hit("first", "First"), hit("second", "Second"))),
    )
    ordered = adapter.invoke(request, carrier)
    assert ordered.status is OperationStatus.SUCCEEDED
    assert [item.resource_id for item in ordered.items] == ["first", "second"]
    assert ordered.extensions["freshness"]["indexed_documents_for_context"] == 2

    cases = (
        (RetrievalIndexReadiness("empty"), OperationStatus.SUCCEEDED, "succeeded", 0),
        (RetrievalIndexReadiness("partial", 1, 2), OperationStatus.DEGRADED_READ, "partial", 1),
        (RetrievalIndexReadiness("stale", 2, 2), OperationStatus.DEGRADED_READ, "stale_index", 2),
        (RetrievalIndexReadiness("wrong_scope", 0, 0), OperationStatus.DEGRADED_READ, "wrong_scope", 0),
    )
    for readiness, expected_status, expected_state, expected_count in cases:
        monkeypatch.setattr(
            capability,
            "retrieve",
            lambda req, readiness=readiness: response(
                req, readiness, (hit("partial", "Partial"),) if readiness.state in {"partial", "stale"} else ()
            ),
        )
        outcome = adapter.invoke(request, carrier)
        assert outcome.status is expected_status
        assert outcome.extensions["read_state"] == expected_state
        assert outcome.extensions["freshness"]["indexed_documents_for_context"] == expected_count

    def unavailable(_request):
        raise RuntimeError("index backend unavailable")

    monkeypatch.setattr(capability, "retrieve", unavailable)
    failed = adapter.invoke(request, carrier)
    assert failed.status is OperationStatus.DEGRADED_READ
    assert failed.extensions["read_state"] == "index_unavailable"
