"""Signs a person in at the desk with OpenID Connect: Keycloak says who they are.

The browser goes to Keycloak and comes back with a code that works once. This program changes the
code for an ID token, which is Keycloak's signed answer to who that was. Before anybody is let in:

- **state** and the cookie: the answer belongs to a sign-in that began in this very browser.
- **iss** in the address: the answer is from our Keycloak.
- **PKCE:** the code is no use to somebody who has only seen it go by.
- **nonce, issuer, audience, expiry and signature** of the ID token: it is Keycloak's answer to
  this question, for this program, and still good.

What has to be remembered in between is in a cookie that only this program can read. So a visitor
who never signs in leaves nothing in the database.
"""

import datetime as dt
import secrets
from base64 import urlsafe_b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from typing import Any, Literal
from urllib.parse import urlencode

import httpx2
import jwt
import structlog
from mcp.client.oauth import Tokens
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from loan_desk.auth.oauth_apps import keycloak_client
from loan_desk.auth.scopes import RESOURCES, scopes_at
from loan_desk.auth.sealing import Sealer
from loan_desk.auth.verifier import (
    CLOCKS_DIFFER_BY,
    KeycloakRefuses,
    KeycloakUnreachable,
    KeycloakVerifier,
    SigningKeys,
)
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Clock
from loan_desk.settings import Settings

logger = structlog.get_logger()

CALLBACK = "/oauth/callback"
PENDING_LASTS = dt.timedelta(minutes=10)
# Keycloak lets somebody in without a password for as long as it remembers them, and that sign-in
# ends when the first one does. One that is nearly over is no use to the agent.
SHORTEST_SIGN_IN = dt.timedelta(minutes=30)

_PROGRAM = "desk-web"


class SignInRefused(Exception):
    """This isn't a good answer to a sign-in that we asked for. The person can start again."""


class PendingSignIn(BaseModel):
    """Goes into the browser's cookie, encrypted."""

    model_config = ConfigDict(frozen=True)

    state: str
    nonce: str
    code_verifier: str
    ends: AwareDatetime
    is_second_try: bool = False


@dataclass(frozen=True)
class NewSignIn:
    person: Actor
    ends: dt.datetime
    is_nearly_over: bool
    tokens: Tokens  # for the loan book, which is where people decide


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    id_token: str
    access_token: str
    refresh_token: str
    expires_in: int
    refresh_expires_in: int
    scope: str
    session_state: str


class _Claims(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    typ: Literal["ID"]
    sub: str = Field(min_length=1)
    azp: Literal["desk-web"]
    nonce: str
    preferred_username: str = Field(min_length=1, max_length=255)


class Login:
    def __init__(self, settings: Settings, keys: SigningKeys, clock: Clock) -> None:
        self._issuer = settings.sign_in_issuer
        self._keycloak_url = settings.keycloak_url
        self._secret = settings.client_secret(_PROGRAM).get_secret_value()
        self._client = keycloak_client(settings, _PROGRAM)
        self._redirect_uri = f"{settings.desk_url}{CALLBACK}"
        self._scopes = ("openid", *sorted(scopes_at(_PROGRAM, "loanbook")))
        self._sealer = Sealer(settings.tokens_key(_PROGRAM), "pending sign-in")
        self._keys = keys
        self._clock = clock

    def begin(self, *, is_second_try: bool = False) -> tuple[str, str]:
        """Where to send the browser, and what to put in its cookie."""
        pending = PendingSignIn(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            code_verifier=secrets.token_urlsafe(64),
            ends=self._clock.now() + PENDING_LASTS,
            is_second_try=is_second_try,
        )
        challenge = urlsafe_b64encode(sha256(pending.code_verifier.encode()).digest()).decode()
        query = {
            "response_type": "code",
            "client_id": _PROGRAM,
            "redirect_uri": self._redirect_uri,
            "scope": " ".join(self._scopes),
            "state": pending.state,
            "nonce": pending.nonce,
            "code_challenge": challenge.rstrip("="),
            "code_challenge_method": "S256",
        }
        address = f"{self._issuer}/protocol/openid-connect/auth?{urlencode(query)}"
        return address, self._sealer.seal(pending.model_dump_json(), CALLBACK).hex()

    def pending(self, cookie: str | None) -> PendingSignIn:
        """What the cookie says. Raises SignInRefused if it is missing, too old or not ours."""
        try:
            opened = self._sealer.open(bytes.fromhex(cookie or ""), CALLBACK)
        except ValueError:
            opened = None
        pending = PendingSignIn.model_validate_json(opened) if opened else None
        if pending is None or self._clock.now() >= pending.ends:
            raise SignInRefused("This sign-in didn't begin in this browser, or it took too long.")
        return pending

    async def finish(self, pending: PendingSignIn, query: Mapping[str, str]) -> NewSignIn:
        """Who has signed in. Raises SignInRefused, KeycloakUnreachable or KeycloakRefuses."""
        if not compare_digest(query.get("state", "").encode(), pending.state.encode()):
            raise SignInRefused("This is the answer to another sign-in than the last one.")
        if query.get("iss") != self._issuer:
            raise SignInRefused("This answer isn't from the desk's own Keycloak.")
        if "error" in query or not query.get("code"):
            logger.info("sign_in_refused", reason="Keycloak said no")
            raise SignInRefused("Keycloak didn't sign you in.")
        now = self._clock.now()  # before Keycloak answers, so that nothing seems to last longer
        said = await self._ask(
            "token",
            {
                "grant_type": "authorization_code",
                "code": query["code"],
                "redirect_uri": self._redirect_uri,
                "code_verifier": pending.code_verifier,
            },
        )
        try:
            answer = _Answer.model_validate(said)
        except ValidationError as error:
            raise SignInRefused("Keycloak's answer isn't complete.") from error
        person = await self._read_id_token(answer.id_token, pending.nonce)
        checked = await KeycloakVerifier("loanbook", self._issuer, self._keys).verify_token(
            answer.access_token
        )
        if checked is None or checked.subject != person.subject:
            raise SignInRefused("Keycloak's token isn't one that the loan book would take.")
        lasts = dt.timedelta(seconds=answer.refresh_expires_in)
        return NewSignIn(
            person=person,
            ends=now + lasts,
            is_nearly_over=lasts < SHORTEST_SIGN_IN,
            tokens=Tokens(
                access_token=answer.access_token,
                refresh_token=answer.refresh_token,
                issued_at=now.timestamp(),
                expires_at=now.timestamp() + answer.expires_in,
                scopes=tuple(answer.scope.split()),
                requested_scopes=self._scopes,
                authorization_server=_metadata_of(self._client),
                resource=RESOURCES["loanbook"],
                client=self._client,
                extra={"session_state": answer.session_state},
            ),
        )

    async def end(self, refresh_token: str) -> None:
        """End the sign-in at Keycloak too, with all that came of it: the agent's part, and that
        the browser gets in again without a password."""
        await self._ask("logout", {"refresh_token": refresh_token})

    async def _read_id_token(self, token: str, nonce: str) -> Actor:
        try:
            key = await self._keys.find(str(jwt.get_unverified_header(token).get("kid")))
            if key is None:
                raise jwt.InvalidKeyError("signed with a key that Keycloak doesn't have")
            claims = _Claims.model_validate(
                jwt.decode(
                    token,
                    key,
                    algorithms=["RS256"],
                    audience=_PROGRAM,
                    issuer=self._issuer,
                    leeway=CLOCKS_DIFFER_BY,
                    options={
                        "require": ["exp", "iat", "iss", "aud", "sub", "nonce"],
                        "strict_aud": True,
                    },
                )
            )
            if not compare_digest(claims.nonce.encode(), nonce.encode()):
                raise jwt.InvalidTokenError("the answer to another question")
        except (jwt.PyJWTError, ValidationError) as error:
            logger.info("sign_in_refused", reason=type(error).__name__)
            raise SignInRefused("Keycloak's answer doesn't say who you are.") from error
        return Actor(subject=claims.sub, name=claims.preferred_username, client_id=_PROGRAM)

    async def _ask(self, endpoint: Literal["token", "logout"], form: dict[str, str]) -> Any:
        try:
            async with httpx2.AsyncClient(trust_env=False, timeout=10) as http:
                answer = await http.post(
                    f"{self._keycloak_url}/protocol/openid-connect/{endpoint}",
                    auth=(_PROGRAM, self._secret),
                    data=form,
                )
                said = answer.json() if answer.content else {}
        except (httpx2.HTTPError, ValueError) as error:
            raise KeycloakUnreachable("Keycloak doesn't answer now.") from error
        if answer.status_code >= 500:
            raise KeycloakUnreachable(f"Keycloak can't answer now ({answer.status_code}).")
        problem = said.get("error") if isinstance(said, dict) else None
        if problem in ("invalid_client", "unauthorized_client"):
            raise KeycloakRefuses(
                f"Keycloak refuses {_PROGRAM}. Is its secret in .env the one that Keycloak was "
                "started with?"
            )
        if endpoint == "token" and answer.status_code != 200:
            raise SignInRefused("Keycloak doesn't take this answer any more.")
        return said


def _metadata_of(client: Any) -> Any:
    assert client.metadata is not None
    return client.metadata
