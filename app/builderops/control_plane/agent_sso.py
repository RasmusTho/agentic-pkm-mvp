"""Agent sign-in with SSO access tokens for the BuilderOps control plane (ADR-0072, #7157).

SSO answers *who is calling*. A host-owned list, separate from the credential manifest, names the
admitted agents with the same scope and repository rules as manifest credentials. Token claims grant
nothing. The list is read on every request, so removing an agent takes effect on the next one.

Off by default. An unusable list or an SSO outage refuses SSO tokens only.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool

from app.builderops.control_plane.auth import (
    IDENTIFIER,
    Credential,
    CredentialConfigurationError,
    parse_permissions,
)
from app.middleware.sso_tokens import (
    TokenRefused,
    TokenVerifier,
    https_url,
    required_text,
    unavailable,
)

_LOG = logging.getLogger("builderops.agent_sso")

CONFIG_FILE_ENV = "BUILDEROPS_AGENT_SSO_CONFIG_FILE"
CONFIG_SCHEMA = "builderops_agent_sso.v1"

#: Decisions that belong to a person. SSO identifies agents, so its list can never grant them.
HUMAN_ONLY_SCOPES = frozenset(
    {"owner_outcomes:confirm", "issue_delivery:approve", "inquiries:approve"}
)


class _AgentList:
    """The provider settings and admitted agents, checked against the credential manifest."""

    def __init__(self, raw: Any, manifest: Iterable[Credential]) -> None:
        if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
            raise ValueError("schema")
        self.issuer = https_url(raw["issuer"])
        self.jwks_url = https_url(raw["jwks_url"])
        self.audience = required_text(raw["audience"])
        self.agents: dict[str, Credential] = {}
        manifest = list(manifest)
        taken_ids = {credential.credential_id for credential in manifest}
        # An agent may keep the principal of its own manifest credential, but never a person's.
        taken_principals = {
            credential.principal for credential in manifest if credential.principal_kind == "human"
        }
        for entry in raw["agents"]:
            subject = required_text(entry["subject"])
            credential_id = required_text(entry["id"])
            principal = required_text(entry["principal"])
            permissions = parse_permissions(entry)
            if permissions.principal_kind == "human" or permissions.scopes & HUMAN_ONLY_SCOPES:
                raise ValueError("human-only grant")
            if not IDENTIFIER.fullmatch(credential_id) or not IDENTIFIER.fullmatch(principal):
                raise ValueError("identifier")
            if (
                subject in self.agents
                or credential_id in taken_ids
                or principal in taken_principals
            ):
                raise ValueError("duplicate agent")
            taken_ids.add(credential_id)
            taken_principals.add(principal)
            self.agents[subject] = Credential(
                credential_id=credential_id,
                principal=principal,
                secret_ref="sso",
                fingerprint=hashlib.sha256(f"{self.issuer}\n{subject}".encode()).hexdigest(),
                scopes=permissions.scopes,
                rotation_generation=1,
                token_length=0,
                repositories=permissions.repositories,
                all_repositories=permissions.all_repositories,
                principal_kind=permissions.principal_kind,
            )


class AgentSsoSignIn:
    def __init__(
        self, config_path: str | Path, *, fetch: Callable[[str], bytes] | None = None
    ) -> None:
        self._path = Path(config_path)
        self._verifier = TokenVerifier(fetch)

    def _load(self, manifest: Iterable[Credential]) -> _AgentList:
        try:
            return _AgentList(json.loads(self._path.read_text(encoding="utf-8")), manifest)
        except (
            OSError, ValueError, KeyError, TypeError, AttributeError, CredentialConfigurationError,
        ) as exc:
            raise unavailable("config_unusable") from exc

    async def admit(self, token: str, manifest: Iterable[Credential]) -> Credential:
        try:
            listed = await run_in_threadpool(self._load, manifest)
            subject = await self._verifier.subject(
                token,
                issuer=listed.issuer,
                audience=listed.audience,
                jwks_url=listed.jwks_url,
            )
            agent = listed.agents.get(subject)
            if agent is None:
                raise TokenRefused(403, "agent_not_admitted", "subject_not_listed")
        except TokenRefused as refused:
            _LOG.warning("agent_sso op=admit outcome=refused reason=%s", refused.reason)
            raise
        _LOG.info("agent_sso op=admit outcome=admitted agent=%s", agent.credential_id)
        return agent

    def agents(self, manifest: Iterable[Credential]) -> list[Credential]:
        """The agents admitted right now; none when the list is unusable."""

        try:
            return list(self._load(manifest).agents.values())
        except TokenRefused:
            return []

    def status(self, manifest: Iterable[Credential]) -> dict[str, Any]:
        try:
            agents = self._load(manifest).agents.values()
        except TokenRefused:
            return {"usable": False, "agents": []}
        return {
            "usable": True,
            "agents": [
                {
                    "id": agent.credential_id,
                    "principal": agent.principal,
                    "scopes": sorted(agent.scopes),
                    "repositories": sorted(agent.repositories),
                    "all_repositories": agent.all_repositories,
                }
                for agent in agents
            ],
        }


__all__ = ["AgentSsoSignIn", "CONFIG_FILE_ENV", "CONFIG_SCHEMA", "HUMAN_ONLY_SCOPES"]
