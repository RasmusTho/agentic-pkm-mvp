"""Disposable MVR-07A test process. Drive the same cutover CLIs as the migration suite."""

from __future__ import annotations

import os
from pathlib import Path

from app.instance.background_supervisor import stored_intent
from app.instance.local_operator_principal import AuthPosture
from app.instance.settings_rebind import _install_dormant_settings_rebind
from tests._mvr03_principal_harness import run_principal_cutover
from tests._mvr06_background_harness import record_mvr05_floor, run_background_cutover_through_cli
from tests._mvr06b_handoff_harness import admin, handoff_through_cli
from tests._mvr06d_many_binding_harness import activate_many_binding, supervisor_for
from tests._mvr_default_vault_harness import new_runtime
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY


def require(ok: bool) -> None:
    if not ok:
        raise RuntimeError("fixture check failed")


def bootstrap(state: Path):
    (state / "host-global").mkdir(mode=0o700)
    runtime = new_runtime(state, channel="test")
    os.environ.update(
        INSTANCE_VAULT_REGISTRY_PATH=str(runtime.layout.registry_path),
        INSTANCE_OWNERSHIP_ROOT=str(runtime.ledger.root),
    )
    from tests._mvr_default_vault_harness import activate

    run_principal_cutover(
        runtime,
        posture=AuthPosture(
            configured_credentials=0,
            credential=None,
            loopback_listener_proven=True,
            companion_proxy_configured=False,
        ),
        existing_install=False,
        channel_id="test",
    )
    record_mvr05_floor(runtime)
    _install_dormant_settings_rebind(runtime.registry, _capability=STORAGE_MUTATION_CAPABILITY)
    require(
        run_background_cutover_through_cli(runtime, bootstrap_kind="channel")["_exit_code"] == 0
    )
    require(handoff_through_cli(runtime)["_exit_code"] == 0)
    admin(runtime).remove("fixture-empty")
    require(stored_intent(runtime.registry.load()).effective_binding_ids() == ())
    require(stored_intent(runtime.registry.load()).explicit_empty)
    require(activate_many_binding(runtime)["_exit_code"] == 0)
    # Authority cutover must pin a scalar rollback target, which production
    # removal forbids retiring. Keep that empty bootstrap anchor entirely in
    # the disposable state volume. Both manifest bindings are ordinary members.
    seed = state / "bootstrap"
    seed.mkdir()
    first = runtime.bootstrap_env_binding(vault_root=seed, watcher_vault_path=seed)
    activate(runtime, first, state)
    return runtime


def api_journey(runtime, roots: list[Path], ids: list[str]) -> str:
    from fastapi.testclient import TestClient
    from app.api.app import app

    # The shipped text-capture scope omits optional external cognition.
    app.state.activation_scope = "text-capture"
    client = TestClient(app)

    def request(method, url, **kwargs):
        response = client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()

    try:
        resolved = request("GET", "/api/instance/dimensions/pair/resolve")
        require([m["vault_binding_id"] for m in resolved["members"]] == ids)
        sessions = [
            request(
                "POST",
                "/api/companion/active-context/selection",
                json={"vault_binding_ids": [binding]},
            )["context_selection_id"]
            for binding in ids
        ]
        require(len(set(sessions)) == 2)
        for binding, session in zip(ids, sessions, strict=True):
            headers = {"X-Active-Context-Session": session}
            notes = request("GET", "/api/companion/vault/notes/scoped", headers=headers)["notes"]
            require(
                [(n["vault_binding_id"], n["path"]) for n in notes if n["path"].startswith("only-")]
                == [(binding, f"only-{binding}.md")]
            )

        result = request(
            "POST",
            "/api/companion/capture/scoped",
            headers={"X-Active-Context-Session": sessions[1]},
            json={"target_binding_id": ids[1], "text": "fixture capture"},
        )
        write = result["governed_write"]
        require(write["decision_token"]["target_binding_id"] == ids[1])
        receipt = write["authority_receipt"]
        require(
            [b["vault_binding_id"] for b in receipt["active_context"]["source_bindings"]]
            == [ids[1]]
        )
        require("fixture capture" in (roots[1] / "Inbox/inbox.md").read_text())
        require(not (roots[0] / "Inbox/inbox.md").exists())
        require(receipt["receipt_id"] in Path(os.environ["INDEX_OUTBOX_PATH"]).read_text())
        return receipt["receipt_id"]
    finally:
        client.close()


class InjectedFailure(Exception):
    """Raise after the write to prove the full cleanup path."""


def exercise(state: Path, roots: list[Path], *, inject_failure: bool = False) -> dict:
    from app.instance.runtime import open_vault_dimension_service
    from app.vault.manager import VaultManager

    from app.instance.binding_removal import DERIVED_PROJECTION_FAMILIES

    runtime = bootstrap(state)
    initial = runtime.registry.load()
    owners = runtime.ledger.load().leases
    dimensions = open_vault_dimension_service(runtime.layout.registry_path)
    default = runtime.default_vault_service()
    supervisors = [supervisor_for(runtime, name) for name in ("watcher", "worker")]
    require(not dimensions.list())
    require(initial.default_vault_binding_id is None)
    ids: list[str] = []
    try:
        for root in roots:
            VaultManager().initialize_vault(root, machine_role="testNode", remember=False)
            binding = runtime.production_register(root, producer="api").vault_binding_id
            ids.append(binding)
            (root / f"only-{binding}.md").write_text("# Fixture\n")
        require(len(set(ids)) == 2)
        default.set(ids[0])
        dimensions.create("pair", display_name="Pair", members=ids)
        for binding in ids:
            admin(runtime).add(binding)
        for supervisor in supervisors:
            running = supervisor.start_all()
            require({item.binding_id for item in running if item.status == "running"} == set(ids))
            require(supervisor.health()["status"] == "healthy")
        receipt = api_journey(runtime, roots, ids)
        if inject_failure:
            raise InjectedFailure
        return {
            "receipt_id": receipt,
            "sessions": True,
            "dimension": True,
            "write": True,
            "health": True,
        }
    except InjectedFailure:
        return {"sessions": False}
    finally:
        for binding in ids:
            admin(runtime).remove(binding)
        for supervisor in supervisors:
            require(all(item.status == "idle" for item in supervisor.reconcile_all()))
        if dimensions.list():
            dimensions.delete("pair")
        if runtime.registry.load().default_vault_binding_id is not None:
            default.clear()
        # No PG connection is configured. The production invalidators cover
        # the configured backend and process exit releases all memory stores.
        for binding, root in zip(ids, roots):
            for _, invalidate in DERIVED_PROJECTION_FAMILIES:
                invalidate(binding, root)
            runtime.remove(binding)
        snapshot = runtime.registry.load()
        require(stored_intent(snapshot).explicit_empty)
        require(not dimensions.list() and snapshot.default_vault_binding_id is None)
        require(snapshot.registrations == initial.registrations)
        require(runtime.ledger.load().leases == owners)
        require(not set(ids).intersection(runtime.ledger.load().leases))
