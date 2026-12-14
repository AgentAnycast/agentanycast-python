"""Check bearer access tokens at an owner-configured OAuth authorization server."""

from __future__ import annotations

import json
from dataclasses import dataclass
from time import time
from urllib.parse import quote_plus

import httpx

from agentanycast.exceptions import AgentAnycastError


class InvalidAccessTokenError(AgentAnycastError):
    """The presented token cannot authorize this resource."""


class TokenIntrospectionUnavailableError(AgentAnycastError):
    """The authorization server did not provide a usable validation response."""


@dataclass(frozen=True)
class OAuthSubject:
    issuer: str
    subject: str
    scopes: frozenset[str]
    client_id: str | None = None
    expires_at: int | None = None

    @property
    def identifier(self) -> str:
        """A stable, unambiguous account identifier across token refreshes."""
        return json.dumps([self.issuer, self.subject], separators=(",", ":"))


class OAuthTokenIntrospection:
    """Check one trusted issuer and exact resource audience on every request.

    Use a client with TLS certificate verification, and credentials for the
    introspection endpoint that belong to the resource owner.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        endpoint: str,
        issuer: str,
        audience: str,
        client_id: str,
        client_secret: str,
    ) -> None:
        for url in (httpx.URL(endpoint), httpx.URL(issuer)):
            if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
                raise ValueError("use an explicit HTTPS issuer and introspection endpoint")
        if not audience or not client_id or not client_secret:
            raise ValueError("audience and introspection client credentials are required")
        self._http = http
        self._endpoint = endpoint
        self._issuer = issuer
        self._audience = audience
        self._auth = httpx.BasicAuth(quote_plus(client_id), quote_plus(client_secret))

    @property
    def audience(self) -> str:
        """The resource audience checked by this verifier."""
        return self._audience

    async def authenticate(self, access_token: str) -> OAuthSubject:
        """Return an authenticated subject with its current access-token scopes."""
        if not access_token or any(character.isspace() for character in access_token):
            raise InvalidAccessTokenError("invalid bearer token")
        try:
            response = await self._http.post(
                self._endpoint,
                auth=self._auth,
                data={"token": access_token, "token_type_hint": "access_token"},
                headers={"Accept": "application/json"},
                follow_redirects=False,
            )
        except httpx.RequestError:
            raise TokenIntrospectionUnavailableError("authorization server unavailable") from None
        if response.status_code != 200:
            raise TokenIntrospectionUnavailableError("authorization server rejected introspection")
        try:
            claims = response.json()
        except ValueError:
            raise TokenIntrospectionUnavailableError("invalid introspection response") from None
        if not isinstance(claims, dict):
            raise TokenIntrospectionUnavailableError("invalid introspection response")

        subject = claims.get("sub")
        audience = claims.get("aud")
        token_type = claims.get("token_type")
        expiration = claims.get("exp")
        not_before = claims.get("nbf", 0)
        scope = claims.get("scope", "")
        current_time = time()
        if (
            claims.get("active") is not True
            or claims.get("iss") != self._issuer
            or not isinstance(subject, str)
            or not subject
            or not self._matches_audience(audience)
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or "cnf" in claims
            or type(expiration) is not int
            or expiration <= current_time
            or type(not_before) is not int
            or not_before > current_time
            or not isinstance(scope, str)
        ):
            raise InvalidAccessTokenError("access token is inactive or outside the resource policy")
        client_id = claims.get("client_id")
        return OAuthSubject(
            self._issuer,
            subject,
            frozenset(scope.split()),
            client_id=client_id if isinstance(client_id, str) and client_id else None,
            expires_at=expiration,
        )

    def _matches_audience(self, claim: object) -> bool:
        if isinstance(claim, str):
            return claim == self._audience
        return (
            isinstance(claim, list)
            and all(isinstance(item, str) for item in claim)
            and self._audience in claim
        )
