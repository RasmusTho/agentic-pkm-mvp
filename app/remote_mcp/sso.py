"""SSO mode of the remote MCP server (ADR-0072 section 7, #7158).

The host-owned ``sso`` setting makes one SSO provider the authorization server for the owner's
connector instead of the embedded one (``oauth.AuthorizationServer``). SSO answers *who is
calling*; the runtime grant still decides, on every request, whether the caller may do anything.

Only the owner's subject, with a token for this connector's own audience, is admitted. The token
and signing-key checks are the shared ones (``app.middleware.sso_tokens``). The embedded server's
client and token records are neither opened nor changed, so removing the setting restores it.
"""

from __future__ import annotations

import time
from typing import Callable

from app.middleware.sso_tokens import TokenRefused, TokenVerifier
from app.remote_mcp.grant import RemoteGrant
from app.remote_mcp.oauth import OAuthConfig, OAuthError, live_grant

#: How a refused token is named to the caller, by status; the reason goes to the log only.
_CALLER_ERRORS = {401: "invalid_token", 403: "access_denied", 503: "temporarily_unavailable"}


class SsoResourceServer:
    """The MCP server as an OAuth resource server that trusts one SSO provider."""

    def __init__(
        self,
        config: OAuthConfig,
        *,
        fetch: Callable[[str], bytes] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if config.sso is None:
            raise ValueError("the SSO setting is missing")
        self.config = config
        self.sso = config.sso
        self._verifier = TokenVerifier(fetch)
        self._clock = clock

    def protected_resource_metadata(self) -> dict[str, object]:
        # No ``scopes_supported``: the scopes belong to the provider, and a client that is given
        # none leaves the choice to it. Authority never comes from a scope here.
        return {
            "resource": self.config.resource,
            "authorization_servers": [self.sso.issuer],
            "bearer_methods_supported": ["header"],
        }

    async def admit(self, presented: str | None) -> RemoteGrant:
        """Return the live runtime grant for the owner's token, or raise ``OAuthError``."""

        if not presented:
            raise OAuthError("invalid_token", "missing access token", status=401)
        try:
            subject = await self._verifier.subject(
                presented,
                issuer=self.sso.issuer,
                audience=self.sso.audience,
                jwks_url=self.sso.jwks_url,
            )
            if subject != self.sso.owner_subject:
                raise TokenRefused(403, "not_the_owner", "subject_not_owner")
        except TokenRefused as refused:
            raise OAuthError(
                _CALLER_ERRORS[refused.status_code],
                "SSO access token refused",
                status=refused.status_code,
                reason=refused.reason,
            ) from refused
        # Judged after the token, so a stranger learns nothing about the grant. A token is not
        # bound to one grant: ending an SSO session is a separate step (docs/SECURITY.md).
        return live_grant(self.config, self._clock)


__all__ = ["SsoResourceServer"]
