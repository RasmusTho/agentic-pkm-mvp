"""Server-owned assembly of an active-context selection (MVR-03).

This is the auth/GOV/WSP join point. It exists so the API router stays a thin transport
shell and so the *derivation* rules -- which are the security-bearing part -- live in one
typed, unit-testable place:

- **principal**: resolved from the private delegated-role record via the server-derived
  auth subject. Never from `appInstallId`, never from a client string, never from a path.
- **instance identity**: read from the registry's `app_install_id`. Carried separately and
  never allowed to derive, equal, or substitute for a principal.
- **workspace**: derived from the authenticated WSP workspace binding, or the typed
  `no_workspace` state when none exists. Never inferred from vault, path, scope, or
  principal.
- **scope / spheres / situated identity**: derived from the server-owned WSP context policy,
  with the canonical legal defaults `"default"`, `[]`, and `None`.
- **action / write class / permission**: *not* derived here at all. They belong to the
  endpoint contract and reach GOV as separate decision inputs per call.

A client can supply exactly one thing: which bindings to select -- either as an explicit
list of registered `vault_binding_id` values, or (MVR-04) as one `dimension_id` that already
exists in the instance registry, which the server resolves here into that same explicit
list. A dimension is a shorthand for bindings the operator already stored; it is never a
projection the client authors, and it changes none of the derivations above.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import time
from uuid import uuid4
from pathlib import Path
from typing import Any, Sequence

from app.governance.binding_authority import RegistryBindingAuthorizer
from app.instance.context_selection import (
    ActiveContextSelectionResolver,
    BindingFact,
    ContextSelectionRecord,
    ContextSelectionStore,
    ResolutionResult,
)
from app.instance.local_operator_principal import (
    AuthPosture,
    LocalOperatorPrincipalRecord,
    PrincipalPreflightError,
    verify_credential,
)
from app.instance.vault_dimensions import (
    DimensionResolution,
    VaultDimensionService,
)
from app.instance.vault_registry import RegistrySnapshot, VaultRegistryStore
from app.domain.active_context_v1 import (
    CANONICAL_DEFAULT_SCOPE,
    AuthSubject,
    PrincipalContext,
    WorkspaceState,
)

#: The selection-management commands' own actions. They are derived from the server-owned
#: endpoint contract, not from anything the client sends, and they are GOV inputs rather
#: than stored selection state.
ACTION_SELECTION_CREATE = "active_context.selection.create"
ACTION_SELECTION_REPLACE = "active_context.selection.replace"
ACTION_SELECTION_INSPECT = "active_context.selection.inspect"
ACTION_SELECTION_CLEAR = "active_context.selection.clear"

WRITE_CLASS_MECHANICAL_SESSION = "mechanical_session_state"
WRITE_CLASS_READ = "read"

PERMISSION_SELECTION_MANAGE = "wsp.active_context.manage_selection"
PERMISSION_SELECTION_READ = "wsp.active_context.read_selection"

#: The MVR-04 dimension-resolution command's own GOV action. It pairs with exactly the
#: selection-management write class and permission above: resolving a dimension is not a
#: distinct privilege and must not acquire one, or grouping would have become an authority
#: path after all.
#:
#: Be precise about what this does and does not mean. GOV is told *which command is asking*,
#: as every caller must be -- so the endpoint contract is legible to a future policy. It is
#: not told *which dimension*, and no dimension id, display name, or membership reaches the
#: authorizer. A future policy could therefore distinguish this command from another
#: command, exactly as it could for any endpoint; it could not distinguish one dimension
#: from another, or a grouped binding from the same binding named explicitly.
ACTION_DIMENSION_RESOLVE = "active_context.dimension.resolve"


class ActiveContextServiceError(RuntimeError):
    """Fail-closed service error."""


class SelectionIntentError(ActiveContextServiceError):
    """The request combined two mutually exclusive forms of selection intent."""


def resolve_principal(
    record: LocalOperatorPrincipalRecord,
    subject: AuthSubject,
    *,
    presented_credential: str | None = None,
) -> PrincipalContext:
    """Map a server-derived auth subject onto the delegated role, or fail closed.

    A governed operation with no resolved principal/delegated role fails closed: there is
    no anonymous fallback and no "derive it from the instance" branch.
    """

    # ADR-0070: ``remote_mcp_grant`` (established only by the remote ingress after it verified
    # the host grant) resolves through the record's subject set like every other subject, so an
    # unbound or revoked remote subject fails closed here.
    if subject == "api_key_credential":
        if not presented_credential:
            raise PrincipalPreflightError(
                "the api_key_credential subject requires the presented credential",
                provisioning_action="present the configured #2223 credential",
            )
        if not verify_credential(record.credential_fingerprint, presented_credential):
            raise PrincipalPreflightError(
                "presented credential does not match the bound delegated role",
                provisioning_action="rotate the credential through the governed command",
            )
    if subject == "agent_sso_token":
        # ADR-0072: the host-owned agent list, checked for this request, is the governed control.
        # The subject is not written to the role record, because an image from before this change
        # refuses a record that names an unknown subject and a rollback would then fail closed.
        return record.principal_for_admitted_agent()
    return record.principal_for(subject)


def derive_workspace_state(snapshot: RegistrySnapshot) -> WorkspaceState:
    """Derive workspace identity from the authenticated WSP workspace binding.

    The current runtime has no WSP workspace binding: workspaces are not yet a shipped
    concept, and the contract forbids inferring one from the vault, path, scope, or
    principal. So the truthful answer today is the *typed* `no_workspace` state -- which is
    explicitly a healthy state, not a missing value.

    When a workspace binding ships, it is read from registry extension state here and
    nowhere else.
    """

    workspaces = (snapshot.extensions or {}).get("workspaceBinding")
    if isinstance(workspaces, dict):
        workspace_id = workspaces.get("workspace_id")
        if isinstance(workspace_id, str) and workspace_id:
            return WorkspaceState.bound(workspace_id)
    return WorkspaceState.none()


def derive_scope(snapshot: RegistrySnapshot) -> str:
    """Derive the cognitive operational scope from the server-owned WSP context policy.

    No narrower scope is declared by the current policy, so the canonical `"default"` value
    applies. A client-supplied scope string can never reach this function.
    """

    policy = (snapshot.extensions or {}).get("wspContextPolicy")
    if isinstance(policy, dict):
        scope = policy.get("scope")
        if isinstance(scope, str) and scope.strip():
            return scope.strip()
    return CANONICAL_DEFAULT_SCOPE


def derive_sphere_memberships(snapshot: RegistrySnapshot) -> tuple[str, ...]:
    """Canonical legal default `[]` until the WSP context supplies memberships."""

    policy = (snapshot.extensions or {}).get("wspContextPolicy")
    if isinstance(policy, dict):
        spheres = policy.get("sphere_memberships")
        if isinstance(spheres, list):
            return tuple(str(item) for item in spheres if isinstance(item, str))
    return ()


def derive_situated_identity(snapshot: RegistrySnapshot) -> str | None:
    """Canonical legal default `None` until the WSP context supplies one."""

    policy = (snapshot.extensions or {}).get("wspContextPolicy")
    if isinstance(policy, dict):
        situated = policy.get("situated_identity")
        if isinstance(situated, str) and situated.strip():
            return situated.strip()
    return None


def binding_revision_for(snapshot: RegistrySnapshot, vault_binding_id: str) -> int:
    """The monotonic path/device/authority-provenance revision of one binding.

    The registry carries one monotonic store revision plus per-entry provenance. A binding's
    own revision is the store revision at which its current path/device/provenance became
    true, recorded in its `extensions`. Entries written before MVR-03 have no recorded
    value, so they fall back to the registry revision -- monotonic and never decreasing,
    which is what the rotation check needs.
    """

    registration = snapshot.registrations.get(vault_binding_id)
    if registration is None:
        return 0
    recorded = (registration.extensions or {}).get("bindingRevision")
    if isinstance(recorded, int) and recorded > 0:
        return recorded
    return snapshot.revision


def binding_facts(snapshot: RegistrySnapshot) -> dict[str, BindingFact]:
    facts: dict[str, BindingFact] = {}
    for binding_id, registration in snapshot.registrations.items():
        facts[binding_id] = BindingFact(
            vault_binding_id=binding_id,
            binding_revision=binding_revision_for(snapshot, binding_id),
            vault_id=registration.vault_id,
            local_instance_id=registration.local_instance_id,
            label=registration.vault_name,
            available=Path(registration.path).is_dir(),
        )
    return facts


def build_authorizer(snapshot: RegistrySnapshot) -> RegistryBindingAuthorizer:
    """Seed the GOV authorizer with current registry truth for every known binding."""

    authorizer = RegistryBindingAuthorizer()
    for binding_id, fact in binding_facts(snapshot).items():
        authorizer.set_binding(
            binding_id,
            fact.binding_revision,
            available=fact.available,
        )
    return authorizer


@dataclass(frozen=True)
class DerivedContext:
    """Everything the server derived for one selection, with nothing client-authored."""

    principal: PrincipalContext
    instance_identity: str
    workspace: WorkspaceState
    scope: str
    sphere_memberships: tuple[str, ...]
    situated_identity: str | None


class ActiveContextSelectionService:
    """Production entrypoint for create / replace / inspect / clear.

    It drives the selection store and never mutates process-global `VaultManager` state --
    structurally, because it holds no reference to it.
    """

    def __init__(
        self,
        *,
        registry_store: VaultRegistryStore,
        principal_record: LocalOperatorPrincipalRecord,
        selection_store: ContextSelectionStore,
    ) -> None:
        self._registry = registry_store
        self._principal_record = principal_record
        self._selections = selection_store

    @property
    def selection_store(self) -> ContextSelectionStore:
        return self._selections

    def derive(
        self,
        subject: AuthSubject,
        *,
        presented_credential: str | None = None,
    ) -> DerivedContext:
        snapshot = self._registry.load()
        return DerivedContext(
            principal=resolve_principal(
                self._principal_record,
                subject,
                presented_credential=presented_credential,
            ),
            instance_identity=snapshot.app_install_id,
            workspace=derive_workspace_state(snapshot),
            scope=derive_scope(snapshot),
            sphere_memberships=derive_sphere_memberships(snapshot),
            situated_identity=derive_situated_identity(snapshot),
        )

    def validate_bindings(self, binding_ids: Sequence[str]) -> None:
        """Reject a selection naming a binding this instance does not know.

        This is an input-validation refusal, not an authorization decision: GOV still
        authorizes every member independently at resolution time.
        """

        snapshot = self._registry.load()
        unknown = [
            binding_id for binding_id in binding_ids if binding_id not in snapshot.registrations
        ]
        if unknown:
            raise ActiveContextServiceError(
                f"unknown vault binding id(s): {sorted(unknown)}"
            )

    def resolve_dimension(
        self,
        dimension_id: str,
        *,
        derived: DerivedContext,
    ) -> DimensionResolution:
        """Turn one stored dimension id into an explicit, authorized binding set.

        The client supplies an *id that must already exist in the instance registry*, and
        nothing else. The server loads the registry, builds the same GOV authorizer the
        normal selection path builds, and asks it about every member independently with
        the endpoint contract's own decision inputs. An unknown, stale, removed, or
        unauthorized member fails the whole call.

        Note what this method does not do: it does not accept a member list, a projection,
        a filter expression, or any dimension the registry does not already hold. There is
        no path from a client string to a binding set except through stored membership
        that an authenticated administrator previously validated.
        """

        snapshot = self._registry.load()
        return VaultDimensionService(self._registry).resolve(
            dimension_id,
            principal=derived.principal,
            action=ACTION_DIMENSION_RESOLVE,
            write_class=WRITE_CLASS_READ,
            required_permission=PERMISSION_SELECTION_MANAGE,
            authorizer=build_authorizer(snapshot),
            snapshot=snapshot,
        )

    def create(
        self,
        *,
        derived: DerivedContext,
        binding_ids: Sequence[str] = (),
        dimension_id: str | None = None,
    ) -> tuple[str, ContextSelectionRecord]:
        resolved_ids, dimension_filter = self._resolve_selection_intent(
            derived=derived, binding_ids=binding_ids, dimension_id=dimension_id
        )
        return self._selections.create(
            principal=derived.principal,
            instance_identity=derived.instance_identity,
            workspace=derived.workspace,
            scope=derived.scope,
            sphere_memberships=derived.sphere_memberships,
            situated_identity=derived.situated_identity,
            binding_ids=resolved_ids,
            dimension_filter=dimension_filter,
        )

    def replace(
        self,
        raw_selection_id: str,
        *,
        derived: DerivedContext,
        binding_ids: Sequence[str] = (),
        dimension_id: str | None = None,
    ) -> ContextSelectionRecord:
        resolved_ids, dimension_filter = self._resolve_selection_intent(
            derived=derived, binding_ids=binding_ids, dimension_id=dimension_id
        )
        return self._selections.replace_bindings(
            raw_selection_id,
            principal=derived.principal,
            instance_identity=derived.instance_identity,
            binding_ids=resolved_ids,
            dimension_filter=dimension_filter,
        )

    def _resolve_selection_intent(
        self,
        *,
        derived: DerivedContext,
        binding_ids: Sequence[str],
        dimension_id: str | None,
    ) -> tuple[tuple[str, ...], Any]:
        """Turn selection intent into the validated explicit binding set that gets stored.

        Exactly one form of intent is accepted. Supplying both an explicit binding list and
        a dimension id is refused rather than merged: a union would be a client-authored
        projection wearing a stored dimension's name, and it is the one shape that could
        let a caller reach past what the dimension actually holds.

        Only the resolved explicit binding set plus the dimension revision is persisted.
        The dimension id is never stored as something to re-expand later.
        """

        if dimension_id is not None and not dimension_id.strip():
            # Present-but-blank is a malformed request, not an absent field. Coercing it to
            # "no dimension" would silently ignore client input -- which is precisely what
            # `docs/contracts/ACTIVE_CONTEXT_SET.md` says must never happen -- and would
            # also let `{"dimension_id": "  ", "vault_binding_ids": [...]}` slip past the
            # both-forms refusal below.
            raise SelectionIntentError("dimension_id was supplied but is blank")
        target = (dimension_id or "").strip() or None
        if target is not None and binding_ids:
            raise SelectionIntentError(
                "selection intent is either explicit vault_binding_ids or one dimension_id, "
                "never both"
            )
        if target is None:
            self.validate_bindings(binding_ids)
            return tuple(binding_ids), None
        resolution = self.resolve_dimension(target, derived=derived)
        return resolution.binding_ids, resolution.as_filter()

    def inspect(
        self, raw_selection_id: str, *, derived: DerivedContext
    ) -> ContextSelectionRecord:
        return self._selections.inspect(
            raw_selection_id,
            principal=derived.principal,
            instance_identity=derived.instance_identity,
        )

    def resolve_request_context(
        self,
        *,
        derived: DerivedContext,
        session_bearer: str | None,
        override_bearer: str | None,
        action: str,
        write_class: str,
        required_permission: str,
    ) -> ResolutionResult:
        """Resolve one explicit request carrier into a server-owned snapshot.

        The one-request override has precedence.  Crucially, a supplied override
        is not allowed to fall back to a valid session/default when it is stale.
        """
        bearer = override_bearer if override_bearer is not None else session_bearer
        selection = (
            self.inspect(bearer, derived=derived) if bearer is not None else None
        )
        snapshot = self._registry.load()
        resolver = self._selections.request_resolver(
            instance_identity=snapshot.app_install_id,
            factory=lambda: ActiveContextSelectionResolver(
                binding_facts=lambda: binding_facts(self._registry.load()),
                registry_revision=lambda: self._registry.load().revision,
                authorizer=_LiveRegistryAuthorizer(self._registry),
                instance_identity=snapshot.app_install_id,
                invalidate_selection=self._selections.invalidate_digest,
            ),
        )
        return resolver.resolve(
            selection=selection,
            principal=derived.principal,
            action=action,
            write_class=write_class,
            required_permission=required_permission,
            default_binding_id=snapshot.default_vault_binding_id,
        )

    def resolve_remote_grant_context(
        self, *, derived: DerivedContext, binding_id: str,
        action: str, write_class: str, required_permission: str,
    ) -> ResolutionResult:
        """ADR-0070: the context the remote grant pins, derived server-side.

        Same one-binding, bearer-free resolution as a sealed compatibility target,
        through the same live GOV authorizer; only the provenance differs.
        """
        result = self._resolve_sealed_target(
            derived=derived, binding_id=binding_id, action=action,
            write_class=write_class, required_permission=required_permission,
            context_prefix="ctx_remote_grant_",
        )
        return replace(result, snapshot=replace(result.snapshot, selection_provenance="remote_grant"))

    def resolve_compatibility_write_context(
        self, *, derived: DerivedContext, binding_id: str,
        action: str, write_class: str, required_permission: str,
    ) -> ResolutionResult:
        """Translate one already-sealed legacy target without consulting a default.

        This ephemeral request snapshot has no bearer and cannot change any
        session. It preserves every server-derived cognitive input.
        """
        result = self._resolve_sealed_target(
            derived=derived, binding_id=binding_id, action=action,
            write_class=write_class, required_permission=required_permission,
            context_prefix="ctx_compatibility_",
        )
        return replace(result, snapshot=replace(result.snapshot, selection_provenance="compatibility_write"))

    def _resolve_sealed_target(
        self, *, derived: DerivedContext, binding_id: str,
        action: str, write_class: str, required_permission: str, context_prefix: str,
    ) -> ResolutionResult:
        snapshot = self._registry.load()
        now = time.time()
        context_id = f"{context_prefix}{uuid4().hex}"
        selection = ContextSelectionRecord(
            context_id=context_id, generation=1,
            selection_capability_digest=hashlib.sha256(context_id.encode()).hexdigest(),
            principal=derived.principal, instance_identity=derived.instance_identity,
            workspace=derived.workspace, scope=derived.scope,
            sphere_memberships=derived.sphere_memberships,
            situated_identity=derived.situated_identity, binding_ids=(binding_id,),
            created_at=now, expires_at=now + 60,
        )
        return ActiveContextSelectionResolver(
            binding_facts=lambda: binding_facts(self._registry.load()),
            registry_revision=lambda: self._registry.load().revision,
            authorizer=_LiveRegistryAuthorizer(self._registry),
            instance_identity=snapshot.app_install_id,
        ).resolve(selection=selection, principal=derived.principal, action=action,
                  write_class=write_class, required_permission=required_permission)

    def clear(self, raw_selection_id: str, *, derived: DerivedContext) -> None:
        self._selections.clear(
            raw_selection_id,
            principal=derived.principal,
            instance_identity=derived.instance_identity,
        )


class _LiveRegistryAuthorizer:
    """Read current registry/GOV truth at the request's authorization fence."""

    def __init__(self, registry: VaultRegistryStore) -> None:
        self._registry = registry

    def authorize(self, request: Any) -> Any:
        return build_authorizer(self._registry.load()).authorize(request)


def current_auth_posture(*, loopback_listener_proven: bool) -> AuthPosture:
    """Read the deployment's real auth posture from server configuration.

    Exactly the sources `app/auth.py` itself reads, so the posture the bootstrap binds and
    the posture the request path admits cannot disagree: `settings.api_key` (env `API_KEY`)
    and `settings.companion_ui_proxy_hosts`.

    `configured_credentials` is therefore 0 or 1 today -- the runtime has one credential
    slot. `AuthPosture` can still *represent* an ambiguous multi-credential posture and
    `preflight_auth_posture` rejects it, because that is a real posture on a native install
    with more than one auth source; it is simply not reachable from this configuration
    reader. Inventing a second env var here would let an operator make bootstrap and the
    admission path disagree about what a credential is.
    """

    from app.settings import settings

    configured = [value for value in (settings.api_key,) if value]
    proxy_hosts = (settings.companion_ui_proxy_hosts or "").strip()
    return AuthPosture(
        configured_credentials=len(configured),
        credential=configured[0] if len(configured) == 1 else None,
        loopback_listener_proven=loopback_listener_proven,
        companion_proxy_configured=bool(proxy_hosts),
    )


__all__ = [
    "ACTION_DIMENSION_RESOLVE",
    "ACTION_SELECTION_CLEAR",
    "ACTION_SELECTION_CREATE",
    "ACTION_SELECTION_INSPECT",
    "ACTION_SELECTION_REPLACE",
    "PERMISSION_SELECTION_MANAGE",
    "PERMISSION_SELECTION_READ",
    "WRITE_CLASS_MECHANICAL_SESSION",
    "WRITE_CLASS_READ",
    "ActiveContextSelectionService",
    "ActiveContextServiceError",
    "SelectionIntentError",
    "DerivedContext",
    "binding_facts",
    "binding_revision_for",
    "build_authorizer",
    "current_auth_posture",
    "derive_scope",
    "derive_situated_identity",
    "derive_sphere_memberships",
    "derive_workspace_state",
    "resolve_principal",
]
