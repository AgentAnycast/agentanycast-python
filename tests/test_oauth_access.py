from __future__ import annotations

from time import time

import httpx
import pytest

from agentanycast.oauth_access import (
    InvalidAccessTokenError,
    OAuthTokenIntrospection,
    TokenIntrospectionUnavailableError,
)

ISSUER = "https://identity.example/realm"


def validator(client: httpx.AsyncClient) -> OAuthTokenIntrospection:
    return OAuthTokenIntrospection(
        client,
        endpoint=ISSUER + "/introspect",
        issuer=ISSUER,
        audience="tasks",
        client_id="resource",
        client_secret="credentials",
    )


def active() -> dict:
    return {
        "iss": ISSUER,
        "active": True,
        "sub": "alice",
        "scope": "diagnose artifact",
        "aud": ["account", "tasks"],
        "exp": int(time()) + 60,
        "token_type": "Bearer",
    }


async def test_refresh_preserves_subject_and_rechecks_token() -> None:
    claims = active()
    seen = []

    def inspect(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        assert request.headers["authorization"].startswith("Basic ")
        assert request.method == "POST"
        return httpx.Response(200, json=claims)

    async with httpx.AsyncClient(transport=httpx.MockTransport(inspect)) as http:
        owner = validator(http)
        first = await owner.authenticate("initial")
        second = await owner.authenticate("refreshed")
        assert first.identifier == second.identifier
        assert first.scopes == {"diagnose", "artifact"}
        assert seen == [
            b"token=initial&token_type_hint=access_token",
            b"token=refreshed&token_type_hint=access_token",
        ]
        claims["active"] = False
        with pytest.raises(InvalidAccessTokenError):
            await owner.authenticate("initial")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("iss", "https://different.example"),
        ("aud", ["unrelated"]),
        ("exp", 0),
        ("sub", ""),
        ("nbf", 4_000_000_000),
        ("token_type", "Refresh"),
        ("cnf", {"jkt": "requires-proof"}),
        ("active", "true"),
    ],
)
async def test_valid_introspection_response_must_match_policy(name: str, value: object) -> None:
    claims = active()
    claims[name] = value
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=claims))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(InvalidAccessTokenError):
            await validator(http).authenticate("token")


async def test_introspection_never_forwards_credentials_on_redirect() -> None:
    contacted = []

    def redirect(request: httpx.Request) -> httpx.Response:
        contacted.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    async with httpx.AsyncClient(
        follow_redirects=True, transport=httpx.MockTransport(redirect)
    ) as http:
        with pytest.raises(TokenIntrospectionUnavailableError):
            await validator(http).authenticate("token")
    assert contacted == [ISSUER + "/introspect"]


async def test_introspection_outage_refuses_authentication() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("authorization server timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable)) as http:
        with pytest.raises(TokenIntrospectionUnavailableError):
            await validator(http).authenticate("token")
