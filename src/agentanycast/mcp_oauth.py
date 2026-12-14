"""Bearer token verification for a standard MCP HTTP resource server."""

from __future__ import annotations

import httpx
from mcp.server.auth.provider import AccessToken

from agentanycast.oauth_access import InvalidAccessTokenError, OAuthTokenIntrospection


class MCPTokenVerifier:
    """Bind MCP access to the configured resource and the verified OAuth principal."""

    def __init__(self, introspection: OAuthTokenIntrospection) -> None:
        resource = httpx.URL(introspection.audience)
        if (
            resource.scheme not in {"http", "https"}
            or not resource.host
            or resource.userinfo
            or resource.fragment
        ):
            raise ValueError("MCP requires an absolute HTTP resource audience")
        self._introspection = introspection

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            principal = await self._introspection.authenticate(token)
        except InvalidAccessTokenError:
            return None
        # MCP uses the issuing client as part of the principal. The resource's
        # own introspection credentials do not identify the calling client.
        if principal.client_id is None:
            return None
        return AccessToken(
            token=token,
            client_id=principal.client_id,
            scopes=sorted(principal.scopes),
            expires_at=principal.expires_at,
            resource=self._introspection.audience,
            subject=principal.subject,
            claims={"iss": principal.issuer},
        )
