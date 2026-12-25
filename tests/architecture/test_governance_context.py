"""Issue #6926: shared context identity and the real governed write boundary."""

from __future__ import annotations

import ast
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.routes import active_context_selection as selections, capture
from app.domain import active_context_v1 as identity
from app.governance.binding_authority import RegistryBindingAuthorizer
from app.governance.governed_write import GovernedWriteAdapter, InvalidDecisionTokenError
from app.instance.active_context_service import ActiveContextSelectionService
from app.instance.context_bound_read import context_bound_read_window
from app.vault import active_context_v1 as public_vault
from scripts import package_registry as registry
from tests._mvr03_principal_harness import principal_store, provisioned_instance
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY
from tests.helpers.vault_settings import initialize_test_vault


ROOT = Path(__file__).resolve().parents[2]


def _imports(source: str) -> set[str]:
    result = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            result.add(node.module)
    return result


def _check_import_boundary(tmp_path: Path) -> None:
    for name in ("binding_authority", "governed_write"):
        source = (ROOT / f"app/governance/{name}.py").read_text()
        imports = _imports(source)
        assert "app.domain.active_context_v1" in imports
        assert not any(m == "app.vault" or m.startswith("app.vault.") for m in imports)
        calls = {
            n.func.id if isinstance(n.func, ast.Name) else n.func.attr
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call) and isinstance(n.func, (ast.Name, ast.Attribute))
        }
        assert not calls & {"__import__", "import_module", "globals"}
    owner = (ROOT / "app/domain/active_context_v1.py").read_text()
    assert not any(m == "app" or m.startswith("app.") for m in _imports(owner))
    assert not any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id in {"__import__", "globals"}
        for n in ast.walk(ast.parse(owner))
    )
    # Exercise the actual ADR-0071 edge detector with an injected local reverse import.
    path = tmp_path / "app/domain/injected.py"
    path.parent.mkdir(parents=True)
    path.write_text("def reverse():\n    from app.vault.active_context_v1 import PrincipalContext\n")
    refs = tuple(registry._iter_import_references(path, tmp_path))
    assert any(
        registry.violated_rule(registry.load_registry(), ref.source, ref.target)
        == "foundation-leaf"
        for ref in refs
    )


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime, first, extra, _ = provisioned_instance(tmp_path, extra_roots=("other",))
    second = extra[0]
    for registration in (first, second):
        initialize_test_vault(Path(registration.path))
        runtime.complete_initialization(
            registration.vault_binding_id,
            vault_id="vault-" + registration.vault_binding_id,
            local_instance_id=registration.local_instance_id,
        )
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(runtime.registry.path))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(runtime.ledger.root))
    monkeypatch.setenv("PKM_ENVIRONMENT", runtime.layout.channel_id)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "Inbox")
    monkeypatch.setattr(capture, "_offer_question_registration_proposal", lambda **_: None)
    selections.reset_selection_store_for_tests()
    client = TestClient(app)
    response = client.post(
        "/api/companion/active-context/selection",
        json={"vault_binding_ids": [first.vault_binding_id, second.vault_binding_id]},
    )
    assert response.status_code == 201, response.text
    return runtime, first, second, client, {
        "X-Active-Context-Session": response.json()["context_selection_id"]
    }


def _public_copy(snapshot):
    """An alternate producer using the preserved public Vault type."""
    values = {field.name: getattr(snapshot, field.name) for field in fields(snapshot)}
    principal = snapshot.principal_context
    values["principal_context"] = public_vault.PrincipalContext(
        **{field.name: getattr(principal, field.name) for field in fields(principal)}
    )
    return public_vault.ActiveContextSetV1(**values)


def test_governance_context_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _check_import_boundary(tmp_path / "injected")
    assert public_vault.PrincipalContext is identity.PrincipalContext
    assert public_vault.ActiveContextSetV1 is identity.ActiveContextSetV1
    # Fresh interpreters prove that import ordering cannot create rival class identities.
    for order in (
        ("app.vault.active_context_v1", "app.governance.governed_write", "app.domain.active_context_v1"),
        ("app.governance.binding_authority", "app.domain.active_context_v1", "app.vault.active_context_v1"),
    ):
        code = (
            "import importlib; "
            f"[importlib.import_module(n) for n in {order!r}]; "
            "from app.domain import active_context_v1 as d; "
            "from app.vault import active_context_v1 as v; "
            "from app.governance import governed_write as g, binding_authority as b; "
            "assert v.PrincipalContext is d.PrincipalContext is b.PrincipalContext; "
            "assert v.ActiveContextSetV1 is d.ActiveContextSetV1 is g.ActiveContextSetV1"
        )
        subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)

    runtime, first, second, client, headers = _setup(tmp_path, monkeypatch)
    original_resolve = ActiveContextSelectionService.resolve_request_context
    original_authorize = RegistryBindingAuthorizer.authorize
    consumer_source = (ROOT / "app/governance/governed_write.py").read_bytes()
    use_public = False
    snapshots, verdicts = [], []

    def resolve(self, **kwargs):
        result = original_resolve(self, **kwargs)
        if use_public:
            result = replace(result, snapshot=_public_copy(result.snapshot))
        snapshots.append(result.snapshot)
        return result

    def authorize(self, request):
        result = original_authorize(self, request)
        if request.action == "companion.capture.append" and request.required_permission == "write":
            verdicts.append((request.vault_binding_id, result.status, result.reason, result.epoch))
        return result

    monkeypatch.setattr(ActiveContextSelectionService, "resolve_request_context", resolve)
    monkeypatch.setattr(RegistryBindingAuthorizer, "authorize", authorize)
    observed = []
    for use_public, text in ((False, "Canonical producer"), (True, "Public producer")):
        verdicts.clear()
        response = client.post(
            "/api/companion/capture/scoped", headers=headers,
            json={"text": text, "target_binding_id": first.vault_binding_id},
        )
        assert response.status_code == 200, response.text
        assert all(isinstance(s, identity.ActiveContextSetV1) for s in snapshots)
        assert {v[0] for v in verdicts} == {first.vault_binding_id, second.vault_binding_id}
        assert all(v[1] == "allow" for v in verdicts)
        observed.append(set(verdicts))
        assert response.json()["governed_write"]["authority_receipt"]["target_binding_id"] == first.vault_binding_id
    assert observed[0] == observed[1]
    assert (ROOT / "app/governance/governed_write.py").read_bytes() == consumer_source
    note = Path(first.path, "Inbox/inbox.md").read_text()
    assert "Canonical producer" in note and "Public producer" in note
    assert not Path(second.path, "Inbox/inbox.md").exists()
    assert (tmp_path / "outbox.jsonl").read_text().count('"capture.inbox.appended"') == 2

    # Historical revisionless contexts remain usable for the existing read path.
    context = snapshots[-1]
    legacy = replace(context, principal_context=replace(context.principal_context, revision=0))
    with context_bound_read_window(legacy, registry_store=runtime.registry) as roots:
        root = next(r.root for r in roots if r.vault_binding_id == first.vault_binding_id)
        assert "Canonical producer" in (root / "Inbox/inbox.md").read_text()


def test_governance_context_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, first, second, client, headers = _setup(tmp_path, monkeypatch)
    single = client.post(
        "/api/companion/active-context/selection", json={"vault_binding_ids": [first.vault_binding_id]}
    )
    assert single.status_code == 201, single.text
    headers = {"X-Active-Context-Session": single.json()["context_selection_id"]}
    original_resolve = ActiveContextSelectionService.resolve_request_context
    # Other API tests may have shadowed the adapter instance's bound method.
    # Observe the actual production entrypoint, including after those tests run.
    original_bind = capture._GOVERNED_WRITE_ADAPTER.bind_context
    original_authorize = RegistryBindingAuthorizer.authorize
    effects = []
    denied = []
    rotated = []

    def forbidden(*args, **kwargs):
        effects.append((args, kwargs))
        pytest.fail(f"{mode}: a refused context reached storage, outbox, or projection")

    monkeypatch.setattr(capture, "append_note_relative", forbidden)
    monkeypatch.setattr(capture, "_emit_capture_event", forbidden)
    monkeypatch.setattr(capture, "_offer_question_registration_proposal", forbidden)
    mode = ""

    def resolve(self, **kwargs):
        if mode == "missing_permission":
            kwargs["required_permission"] = ""
        result = original_resolve(self, **kwargs)
        if mode == "lookalike":
            s = result.snapshot
            fake = SimpleNamespace(**{field.name: getattr(s, field.name) for field in fields(s)})
            fake.binding_ids = s.binding_ids
            fake.require_effect_capable = lambda: None
            return replace(result, snapshot=fake)
        if mode == "degraded":
            return replace(result, snapshot=replace(
                result.snapshot, posture="degraded", degraded_reason="binding_unavailable"
            ))
        if mode in {"unrevisioned_principal", "missing_revision", "wrong_revision"}:
            principal = result.snapshot.principal_context
            if mode == "unrevisioned_principal":
                principal = public_vault.PrincipalContext(
                    principal_id=principal.principal_id,
                    principal_kind=principal.principal_kind,
                    subject=principal.subject,
                )
            elif mode == "missing_revision":
                principal = SimpleNamespace(
                    principal_id=principal.principal_id,
                    principal_kind=principal.principal_kind,
                    subject=principal.subject,
                )
            else:
                principal = replace(principal, revision=principal.revision + 1)
            return replace(result, snapshot=replace(result.snapshot, principal_context=principal))
        return result

    def bind(grant, **kwargs):
        bound = original_bind(grant, **kwargs)
        if mode == "stale_principal":
            principal_store(runtime).rotate_credential(
                credential="synthetic-rotation", _capability=STORAGE_MUTATION_CAPABILITY
            )
            rotated.append(mode)
        return bound

    def authorize(self, request):
        result = original_authorize(self, request)
        if mode == "denied_member" and request.vault_binding_id == second.vault_binding_id:
            denied.append(request)
            return replace(result, status="deny", reason="permission_denied")
        return result

    monkeypatch.setattr(ActiveContextSelectionService, "resolve_request_context", resolve)
    # Restore the instance dictionary exactly; setattr on a bound method would
    # leave a shadowing attribute after monkeypatch teardown.
    monkeypatch.setitem(vars(capture._GOVERNED_WRITE_ADAPTER), "bind_context", bind)
    monkeypatch.setattr(RegistryBindingAuthorizer, "authorize", authorize)
    for case in (
        "lookalike", "degraded", "missing_permission", "denied_member", "disallowed_member",
        "wrong_revision", "missing_revision", "unrevisioned_principal", "stale_principal",
    ):
        mode = ""
        selection = client.post(
            "/api/companion/active-context/selection",
            json={"vault_binding_ids": [first.vault_binding_id, second.vault_binding_id]
                  if case == "denied_member" else [first.vault_binding_id]},
        )
        assert selection.status_code == 201, selection.text
        headers = {"X-Active-Context-Session": selection.json()["context_selection_id"]}
        mode = case
        target = second.vault_binding_id if mode == "disallowed_member" else first.vault_binding_id
        response = client.post(
            "/api/companion/capture/scoped", headers=headers,
            json={"text": "Forbidden", "target_binding_id": target},
        )
        assert response.status_code == (403 if mode in {"missing_permission", "denied_member"} else 409), (mode, response.text)
        assert not effects
        assert not Path(first.path, "Inbox/inbox.md").exists()
        assert not Path(second.path, "Inbox/inbox.md").exists()
        assert not (tmp_path / "outbox.jsonl").exists()

    assert rotated == ["stale_principal"]
    assert denied and all(r.required_permission == "write" for r in denied)
    # Reject a structural imitation before a grant can be bound.
    sample = SimpleNamespace(require_effect_capable=lambda: None, binding_ids=(first.vault_binding_id,))
    with pytest.raises(InvalidDecisionTokenError, match="ActiveContextSetV1"):
        GovernedWriteAdapter().bind_context(None, context=sample, target_binding_id=first.vault_binding_id)
