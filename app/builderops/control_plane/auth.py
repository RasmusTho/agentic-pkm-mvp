"""Scoped bearer authentication for the independent BuilderOps service."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.concurrency import run_in_threadpool

from app.middleware.sso_tokens import TokenRefused, contains_token, looks_like_token

if TYPE_CHECKING:
    from app.builderops.control_plane.agent_sso import AgentSsoSignIn


class CredentialConfigurationError(RuntimeError):
    """Raised when the host-owned credential configuration is unusable."""


#: Decisions that belong to a person. SSO identifies agents, so its list can never grant them.
HUMAN_ONLY_SCOPES = frozenset(
    {"owner_outcomes:confirm", "issue_delivery:approve", "inquiries:approve"}
)

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")
_REPOSITORY_SCOPE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Credential:
    credential_id: str
    principal: str
    secret_ref: str
    fingerprint: str
    scopes: frozenset[str]
    rotation_generation: int
    token_length: int
    repositories: frozenset[str] = frozenset()
    all_repositories: bool = False
    principal_kind: str = "agent"

    def may_address(self, repository: str) -> bool:
        """Return whether this credential is granted authority for ``repository``.

        Fail closed by default: a credential that declares neither
        ``repositories`` nor the explicit ``all_repositories`` opt-in may
        address NO repository. A credential that declares ``repositories`` is
        bound to exactly that set (canonical ``owner/name``, lowercased).
        ``all_repositories=True`` is a distinct, explicit, unambiguous opt-in
        for the small set of credentials (e.g. the privileged executor) that
        legitimately need unrestricted repo addressing; it is never implied by
        an absent or empty ``repositories`` list.
        """
        if self.all_repositories:
            return True
        return repository.strip().lower() in self.repositories


@dataclass(frozen=True)
class Permissions:
    scopes: frozenset[str]
    repositories: frozenset[str]
    all_repositories: bool
    principal_kind: str


def parse_permissions(raw: dict[str, Any]) -> Permissions:
    """Validate the grants of one caller; the same rules apply to every kind of sign-in."""

    scopes_raw = raw.get("scopes")
    if not isinstance(scopes_raw, list) or not scopes_raw:
        raise CredentialConfigurationError("BuilderOps credential scopes are required")
    if not all(
        isinstance(scope, str)
        and re.fullmatch(r"[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*", scope)
        for scope in scopes_raw
    ) or len(set(scopes_raw)) != len(scopes_raw):
        raise CredentialConfigurationError(
            "BuilderOps credential scopes must be unique bounded identifiers"
        )
    scopes = frozenset(scopes_raw)
    repositories_raw = raw.get("repositories", [])
    if not isinstance(repositories_raw, list) or not all(
        isinstance(repository, str)
        and _REPOSITORY_SCOPE.fullmatch(repository.strip()) is not None
        and not any(part in {".", ".."} for part in repository.strip().split("/"))
        for repository in repositories_raw
    ):
        raise CredentialConfigurationError(
            "BuilderOps credential repositories must be bounded owner/name references"
        )
    repositories = frozenset(repository.strip().lower() for repository in repositories_raw)
    if len(repositories) != len(repositories_raw):
        raise CredentialConfigurationError(
            "BuilderOps credential repositories must be unique"
        )
    all_repositories_raw = raw.get("all_repositories", False)
    if type(all_repositories_raw) is not bool:
        raise CredentialConfigurationError(
            "BuilderOps credential all_repositories must be a boolean"
        )
    if all_repositories_raw and repositories:
        raise CredentialConfigurationError(
            "a BuilderOps credential must not combine all_repositories with an "
            "explicit repositories list; the combination is ambiguous"
        )
    principal_kind = raw.get("principal_kind", "agent")
    if not isinstance(principal_kind, str) or principal_kind not in {"human", "agent", "service"}:
        raise CredentialConfigurationError("invalid principal kind")
    if "owner_outcomes:confirm" in scopes and principal_kind != "human":
        raise CredentialConfigurationError("owner confirmation is a human-only grant")
    return Permissions(scopes, repositories, all_repositories_raw, principal_kind)


@dataclass
class ReservedNames:
    """Manifest names an SSO agent may never use; a revoked credential keeps its names."""

    credential_ids: set[str] = field(default_factory=set)
    people: set[str] = field(default_factory=set)


class CredentialRegistry:
    """Resolve revocable credentials from host secret files on every request.

    The manifest contains metadata and secret-file references only. Raw bearer
    material is read transiently and is never returned by this object.

    With ``agent_sso``, a caller may present an SSO access token instead (ADR-0072). The manifest is
    always tried first and never depends on SSO, so it stays the emergency access.
    """

    def __init__(
        self, manifest_path: str | Path, *, agent_sso: AgentSsoSignIn | None = None
    ) -> None:
        self.manifest_path = Path(manifest_path)
        self._agent_sso = agent_sso
        self._lock = threading.Lock()
        self._failures = 0

    @staticmethod
    def _fingerprint(secret: str) -> str:
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()

    def _entries(self, reserved: ReservedNames | None = None) -> list[tuple[Credential, str]]:
        try:
            document = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialConfigurationError("BuilderOps credential manifest is unavailable") from exc
        raw_entries = document.get("credentials") if isinstance(document, dict) else None
        if not isinstance(raw_entries, list) or not raw_entries:
            raise CredentialConfigurationError("BuilderOps credential manifest has no credentials")
        entries: list[tuple[Credential, str]] = []
        credential_ids: set[str] = set()
        verifiers: set[str] = set()
        for raw in raw_entries:
            if not isinstance(raw, dict):
                raise CredentialConfigurationError("invalid BuilderOps credential metadata")
            try:
                credential_id_raw = raw["id"]
                principal_raw = raw["principal"]
                secret_ref_raw = raw["secret_ref"]
                raw_generation = raw["rotation_generation"]
                if not all(
                    type(value) is str
                    for value in (credential_id_raw, principal_raw, secret_ref_raw)
                ) or type(raw_generation) is not int:
                    raise ValueError
                credential_id = credential_id_raw.strip()
                principal = principal_raw.strip()
                secret_ref = secret_ref_raw.strip()
                generation = raw_generation
            except (KeyError, TypeError, ValueError) as exc:
                raise CredentialConfigurationError("invalid BuilderOps credential metadata") from exc
            if (
                IDENTIFIER.fullmatch(credential_id) is None
                or IDENTIFIER.fullmatch(principal) is None
                or re.fullmatch(
                    r"(?:host-secret|keychain):[A-Za-z0-9][A-Za-z0-9_./:@-]{0,255}",
                    secret_ref,
                )
                is None
                or generation < 1
            ):
                raise CredentialConfigurationError("invalid BuilderOps credential metadata")
            if credential_id in credential_ids:
                raise CredentialConfigurationError("duplicate BuilderOps credential id")
            credential_ids.add(credential_id)
            permissions = parse_permissions(raw)
            if reserved is not None:
                reserved.credential_ids.add(credential_id)
                if permissions.principal_kind == "human" or permissions.scopes & HUMAN_ONLY_SCOPES:
                    reserved.people.add(principal)
            revoked = raw.get("revoked", False)
            if type(revoked) is not bool:
                raise CredentialConfigurationError("invalid BuilderOps credential metadata")
            if revoked:
                continue
            verifier_raw = raw.get("verifier_sha256", "")
            secret_file_value = raw.get("secret_file", "")
            if type(verifier_raw) is not str or type(secret_file_value) is not str:
                raise CredentialConfigurationError("invalid BuilderOps credential metadata")
            verifier = verifier_raw.strip().lower()
            secret_file_raw = secret_file_value.strip()
            if verifier and secret_file_raw:
                raise CredentialConfigurationError(
                    "credential metadata must use either a verifier or a secret file"
                )
            if verifier:
                if len(verifier) != 64 or any(char not in "0123456789abcdef" for char in verifier):
                    raise CredentialConfigurationError("invalid BuilderOps credential verifier")
                token_length = raw.get("token_length")
                if type(token_length) is not int or not 8 <= token_length <= 512:
                    raise CredentialConfigurationError(
                        "verifier-only credentials require a bounded token_length"
                    )
            elif secret_file_raw:
                try:
                    secret = Path(secret_file_raw).read_text(encoding="utf-8").strip()
                except OSError as exc:
                    raise CredentialConfigurationError(
                        "BuilderOps credential secret is unavailable"
                    ) from exc
                if not secret:
                    raise CredentialConfigurationError("BuilderOps credential secret is empty")
                token_length = len(secret)
                declared_length = raw.get("token_length", token_length)
                if type(declared_length) is not int or declared_length != token_length:
                    raise CredentialConfigurationError(
                        "credential token_length does not match its secret file"
                    )
                if not 8 <= token_length <= 512:
                    raise CredentialConfigurationError(
                        "BuilderOps credential token length is outside the bounded range"
                    )
                verifier = self._fingerprint(secret)
            else:
                raise CredentialConfigurationError("BuilderOps credential verifier is required")
            if verifier in verifiers:
                raise CredentialConfigurationError("duplicate BuilderOps credential verifier")
            verifiers.add(verifier)
            entries.append(
                (
                    Credential(
                        credential_id=credential_id,
                        principal=principal,
                        secret_ref=secret_ref,
                        fingerprint=verifier,
                        scopes=permissions.scopes,
                        rotation_generation=generation,
                        token_length=token_length,
                        repositories=permissions.repositories,
                        all_repositories=permissions.all_repositories,
                        principal_kind=permissions.principal_kind,
                    ),
                    verifier,
                )
            )
        return entries

    def authenticate(self, bearer: str | None) -> Credential | None:
        """Return the manifest credential for ``bearer``; SSO tokens are judged by ``admit``."""

        match = self._manifest_match(bearer, self._entries()) if bearer else None
        if match is None:
            self.record_failure()
        return match

    async def admit(self, bearer: str | None) -> Credential | None:
        """Return the caller for ``bearer``: a manifest credential or an admitted SSO agent.

        Raises ``TokenRefused`` for an SSO token that is refused or cannot be checked.
        """

        sso = self._agent_sso
        if sso is None or bearer is None or not looks_like_token(bearer):
            return await run_in_threadpool(self.authenticate, bearer)

        reserved = ReservedNames()

        def manifest() -> Credential | None:
            return self._manifest_match(bearer, self._entries(reserved))

        match = await run_in_threadpool(manifest)
        if match is not None:
            return match
        try:
            return await sso.admit(bearer, reserved)
        except TokenRefused:
            self.record_failure()
            raise

    def _manifest_match(
        self, bearer: str, entries: list[tuple[Credential, str]]
    ) -> Credential | None:
        match: Credential | None = None
        supplied = self._fingerprint(bearer)
        for credential, expected_verifier in entries:
            if hmac.compare_digest(supplied, expected_verifier):
                match = credential
        return match

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1

    def current_credential(self, credential_id: str) -> Credential | None:
        """Re-read non-secret permission metadata, including revocation/rotation."""
        reserved = ReservedNames()
        manifest = [credential for credential, _ in self._entries(reserved)]
        agents = self._agent_sso.agents(reserved) if self._agent_sso is not None else []
        return next(
            (item for item in (*manifest, *agents) if item.credential_id == credential_id), None
        )

    def has_owner_outcome_grant(self, repository: str, principal: str) -> bool:
        """Current human eligibility; credential rotation is not a decision slot."""
        return any(credential.principal == principal and credential.principal_kind == "human"
                   and credential.may_address(repository)
                   and {"records:write", "receipts:read", "owner_outcomes:confirm"}.issubset(credential.scopes)
                   for credential, _ in self._entries())

    def has_issue_delivery_approval_grant(self, repository: str, principal: str) -> bool:
        """Return whether the current human credential may approve one Issue.

        Issue delivery is intentionally a distinct grant.  Inquiry approval,
        generic record writes, and dispatcher/task scopes never satisfy it.
        """

        return any(
            credential.principal == principal
            and credential.principal_kind == "human"
            and credential.may_address(repository)
            and "issue_delivery:approve" in credential.scopes
            for credential, _ in self._entries()
        )

    def has_issue_delivery_execute_grant(self, repository: str, principal: str) -> bool:
        """Return whether a destination has the separate execute grant."""

        return any(
            credential.principal == principal
            and credential.may_address(repository)
            and "issue_delivery:execute" in credential.scopes
            for credential, _ in self._entries()
        )

    def has_issue_delivery_read_grant(self, repository: str, principal: str) -> bool:
        """Return whether a destination has the separate readback grant."""

        return any(
            credential.principal == principal
            and credential.may_address(repository)
            and "issue_delivery:read" in credential.scopes
            for credential, _ in self._entries()
        )

    def is_registered_secret(self, value: str) -> bool:
        """Check a candidate without retaining or returning raw credential material."""
        fingerprint = self._fingerprint(value)
        return any(
            hmac.compare_digest(fingerprint, verifier)
            for _credential, verifier in self._entries()
        )

    def contains_registered_secret(self, value: str) -> bool:
        """Detect registered bearer tokens embedded as ordinary scalar text."""

        if self._agent_sso is not None and contains_token(value):
            return True
        candidates = {value.strip()}
        candidates.update(
            token
            for token in re.split(r"[\s\"'`,;()\[\]{}<>]+", value)
            if token
        )
        entries = self._entries()
        if any(
            hmac.compare_digest(self._fingerprint(candidate), verifier)
            for candidate in candidates
            for _credential, verifier in entries
        ):
            return True
        for credential, verifier in entries:
            length = credential.token_length
            if len(value) < length:
                continue
            if any(
                hmac.compare_digest(
                    self._fingerprint(value[offset : offset + length]), verifier
                )
                for offset in range(len(value) - length + 1)
            ):
                return True
        return False

    def status(self) -> dict[str, Any]:
        reserved = ReservedNames()
        entries = [credential for credential, _secret in self._entries(reserved)]
        with self._lock:
            failures = self._failures
        agent_sso = {} if self._agent_sso is None else {"agent_sso": self._agent_sso.status(reserved)}
        return {
            **agent_sso,
            "configured": True,
            "credential_count": len(entries),
            "failures_total": failures,
            "credentials": [
                {
                    "id": entry.credential_id,
                    "principal": entry.principal,
                    "secret_ref": entry.secret_ref,
                    "fingerprint": entry.fingerprint,
                    "scopes": sorted(entry.scopes),
                    "repositories": sorted(entry.repositories),
                    "all_repositories": entry.all_repositories,
                    "rotation_generation": entry.rotation_generation,
                    "token_length": entry.token_length,
                }
                for entry in entries
            ],
        }


class CredentialRateLimiter:
    """Small per-principal fixed-window limiter for the independent service."""

    def __init__(self, requests_per_minute: int = 120) -> None:
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self.requests_per_minute = requests_per_minute
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}
        self._rejections = 0

    def allow(self, principal: str) -> bool:
        window = int(time.monotonic() // 60)
        with self._lock:
            prior_window, count = self._windows.get(principal, (window, 0))
            if prior_window != window:
                count = 0
            if count >= self.requests_per_minute:
                self._rejections += 1
                self._windows[principal] = (window, count)
                return False
            self._windows[principal] = (window, count + 1)
            return True

    def status(self) -> dict[str, int | bool]:
        with self._lock:
            rejections = self._rejections
        return {
            "enabled": True,
            "requests_per_minute": self.requests_per_minute,
            "rejections_total": rejections,
        }


__all__ = [
    "Credential",
    "CredentialConfigurationError",
    "CredentialRateLimiter",
    "CredentialRegistry",
]
