"""Checks a token: is it from our Keycloak, for this server, and still good?

A token is a short text that Keycloak has signed. It says who the person is, through which program
they came, what they may do and until when. Nothing here is taken from a token before its signature
has been checked, apart from the name of the key to check it with.
"""

import asyncio
import datetime as dt
from typing import Literal

import httpx2
import jwt
import structlog
from mcp.server.auth.provider import AccessToken
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from loan_desk.auth.scopes import CLIENT_SCOPES, READ_SCOPE, RESOURCES, TOOL_SCOPES, ServerName
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Clock

logger = structlog.get_logger()

_KEYS_LAST = dt.timedelta(hours=1)
_LOOKS_AGAIN_AFTER = dt.timedelta(seconds=5)  # or anybody could have us ask Keycloak all day
CLOCKS_DIFFER_BY = dt.timedelta(seconds=5)


class KeycloakUnreachable(Exception):
    """Nobody can be let in or turned away until Keycloak answers."""


class KeycloakRefuses(Exception):
    """Keycloak doesn't take the program itself, whoever is signed in. That is a wrong setting."""


class _Claims(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    # A sign-in also gives other signed texts, which aren't for a server: an ID or a refresh token.
    typ: Literal["Bearer"]
    sub: str = Field(min_length=1)
    azp: str
    scope: str
    exp: int
    iss: str
    preferred_username: str = Field(min_length=1, max_length=255)


class SigningKeys:
    """Keycloak's public keys, by id. They are fetched again when a token names a new one."""

    def __init__(self, keycloak_url: str, clock: Clock) -> None:
        self._url = f"{keycloak_url}/protocol/openid-connect/certs"
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: dt.datetime | None = None
        self._failed_at: dt.datetime | None = None
        self._lock = asyncio.Lock()

    async def find(self, key_id: str) -> jwt.PyJWK | None:
        if key_id not in self._keys or self._is_past(self._fetched_at, _KEYS_LAST):
            async with self._lock:  # only one asks, and the others then have the answer
                is_unknown = key_id not in self._keys
                lasts = _LOOKS_AGAIN_AFTER if is_unknown else _KEYS_LAST
                if self._is_past(self._fetched_at, lasts):
                    await self._fetch()
        return self._keys.get(key_id)

    def _is_past(self, moment: dt.datetime | None, lasts: dt.timedelta) -> bool:
        return moment is None or self._clock.now() - moment > lasts

    async def _fetch(self) -> None:
        # If Keycloak hangs, whoever is waiting shouldn't each have to find that out.
        if not self._is_past(self._failed_at, _LOOKS_AGAIN_AFTER):
            raise KeycloakUnreachable(f"Keycloak gave no keys at {self._url} just now.")
        try:
            async with httpx2.AsyncClient(trust_env=False, timeout=5) as http:
                answer = await http.get(self._url)
                answer.raise_for_status()
                keys = jwt.PyJWKSet.from_dict(answer.json()).keys
        except (httpx2.HTTPError, ValueError, jwt.PyJWTError) as error:
            self._failed_at = self._clock.now()
            raise KeycloakUnreachable(f"Keycloak gives no keys at {self._url}.") from error
        self._keys = {
            key.key_id: key for key in keys if key.key_id and key.public_key_use in (None, "sig")
        }
        self._fetched_at = self._clock.now()


class KeycloakVerifier:
    """A TokenVerifier of the MCP SDK, for one server."""

    def __init__(self, server: ServerName, issuer: str, keys: SigningKeys) -> None:
        self._server: ServerName = server
        self._issuer = issuer
        self._keys = keys

    async def verify_token(self, token: str) -> AccessToken | None:
        """What a token allows here, or None if it isn't good. Raises KeycloakUnreachable."""
        resource = RESOURCES[self._server]
        try:
            key = await self._keys.find(str(jwt.get_unverified_header(token).get("kid")))
            if key is None:
                raise jwt.InvalidKeyError("signed with a key that Keycloak doesn't have")
            claims = _Claims.model_validate(
                jwt.decode(
                    token,
                    key,
                    algorithms=["RS256"],
                    audience=resource,
                    issuer=self._issuer,
                    leeway=CLOCKS_DIFFER_BY,
                    # strict_aud: made out to this server alone. One that is good at both could be
                    # taken from one and used at the other.
                    options={"require": ["exp", "iat", "iss", "aud", "sub"], "strict_aud": True},
                )
            )
            if claims.azp not in CLIENT_SCOPES:
                raise jwt.InvalidTokenError("given to a program that has no business here")
        except (jwt.PyJWTError, ValidationError) as error:
            # Which check failed is for the log. The caller only hears that the token is no good.
            logger.info("token_refused", server=self._server, reason=type(error).__name__)
            return None
        here = {READ_SCOPE[self._server], *TOOL_SCOPES[self._server].values()}
        granted = here & CLIENT_SCOPES[claims.azp] & set(claims.scope.split())
        return AccessToken(
            token=token,
            client_id=claims.azp,
            scopes=sorted(granted),
            expires_at=claims.exp,
            resource=resource,
            subject=claims.sub,
            claims={"iss": claims.iss, "preferred_username": claims.preferred_username},
        )


def actor_of(token: AccessToken) -> Actor:
    """The person and the program that a checked token names."""
    assert token.subject is not None
    assert token.claims is not None
    return Actor(
        subject=token.subject,
        name=token.claims["preferred_username"],
        client_id=token.client_id,
    )
