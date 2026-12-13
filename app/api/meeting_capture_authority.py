"""Governed write authority for the Companion's desktop meeting controls (#6770).

The meeting control routes are ordinary sealed Companion routes (the pre-05C compatibility seal).
Like the compatibility capture path in ``app.api.routes.capture``, they derive a compatibility
write context for the selected vault's registered binding, and the transcript is written only
inside a context-bound write window opened with a GOV decision token for the exact locator.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from fastapi import Request

from app.api.routes.active_context_selection import build_selection_service, get_selection_store
from app.auth import resolve_auth_subject
from app.governance.governed_write import GovernedWriteAdapter
from app.instance.context_bound_write import context_bound_write_window
from app.instance.filesystem_identity import resolve_filesystem_root_identity, same_filesystem_root
from app.instance.vault_registry import VaultRegistryStore
from app.write_guard import DEFAULT_WRITE_GUARD

MEETING_HOST_ACTOR = "companion-meeting-host"

Authorize = Callable[[str], AbstractContextManager[Any]]


def _registry() -> VaultRegistryStore | None:
    path = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
    return VaultRegistryStore(Path(path)) if path else None


def compatibility_binding_id(vault_root: Path) -> str | None:
    """The one registered binding whose root is this vault, or None."""
    registry = _registry()
    if registry is None:
        return None
    identity = resolve_filesystem_root_identity(vault_root)
    matches = [
        registration.vault_binding_id
        for registration in registry.load().registrations.values()
        if same_filesystem_root(resolve_filesystem_root_identity(registration.path), identity)
    ]
    return matches[0] if len(matches) == 1 else None


def governed_authorize(
    request: Request, *, binding_id: str, action: str, write_class: str
) -> Authorize:
    """Bind the request's compatibility write context; each call opens one governed window."""
    registry = _registry()
    if registry is None:
        raise LookupError("the instance vault registry is not configured")
    service = build_selection_service(get_selection_store())
    credential = request.headers.get("X-API-Key")
    derived = service.derive(
        resolve_auth_subject(request, credential), presented_credential=credential
    )
    context = service.resolve_compatibility_write_context(
        derived=derived,
        binding_id=binding_id,
        action=action,
        write_class=write_class,
        required_permission="write",
    ).snapshot

    @contextmanager
    def authorize(resource: str) -> Iterator[None]:
        gov = GovernedWriteAdapter()
        fields = {
            "action": action,
            "write_class": write_class,
            "actor": MEETING_HOST_ACTOR,
            "resource": resource,
        }
        grant = gov.issue_decision_token(write_guard=DEFAULT_WRITE_GUARD, **fields)
        grant = gov.bind_context(grant, context=context, target_binding_id=binding_id)
        with context_bound_write_window(
            context,
            target_binding_id=binding_id,
            token=grant.decision_token,
            registry_store=registry,
            **fields,
        ):
            yield

    return authorize


__all__ = ["MEETING_HOST_ACTOR", "compatibility_binding_id", "governed_authorize"]
