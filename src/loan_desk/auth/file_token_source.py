"""Tokens from a sign-in that is kept in a file, until phase 7 keeps them in the database.

The file holds a refresh token. With it, and with the program's own secret, Keycloak gives a new
token for one server at a time, for as long as the sign-in lasts: up to 8 hours. The file itself
never changes, so any number of workers can use it at once.

``<sign-in folder>/<client>/<user name>.json``. The worker is only given the folder of the agent's
client, so it can't reach the sign-in of an approver.
"""

import asyncio
import datetime as dt
from collections.abc import Callable
from functools import cache
from pathlib import Path

import httpx2
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from loan_desk.auth.scopes import ROLES, ClientId, ServerName, scopes_at
from loan_desk.auth.verifier import KeycloakUnreachable, KeycloakVerifier, SigningKeys, actor_of
from loan_desk.clock import SystemClock
from loan_desk.ports import Clock, SignInNeeded, Token, TokenSource
from loan_desk.settings import Settings

HOW_TO_SIGN_IN = "Sign in again: uv run python -m tests.support.keycloak_sign_in"


class SavedSignIn(BaseModel):
    """What is in the file."""

    model_config = ConfigDict(frozen=True)

    refresh_token: SecretStr


def sign_in_file(folder: Path, client_id: ClientId, person: str) -> Path:
    name = person.casefold()
    if not name or name.startswith(".") or Path(name).name != name or "\0" in name:
        raise SignInNeeded(f"{person!r} can't be a user name.")
    return folder / client_id / f"{name}.json"


class FileTokenSource:
    """A TokenSource for one person and one program."""

    def __init__(
        self,
        file: Path,
        person: str,
        client_id: ClientId,
        client_secret: SecretStr,
        *,
        issuer: str,
        keycloak_url: str,
        clock: Clock,
    ) -> None:
        self._file = file
        self._person = person
        self._client_id: ClientId = client_id
        self._client_secret = client_secret
        self._issuer = issuer
        self._keycloak_url = keycloak_url
        self._keys = SigningKeys(keycloak_url, clock)
        self._clock = clock
        self._sign_in: SavedSignIn | None = None
        self._tokens: dict[ServerName, Token] = {}
        self._lock = asyncio.Lock()

    async def token(
        self, server: ServerName, *, good_for: dt.timedelta = dt.timedelta(minutes=1)
    ) -> Token:
        async with self._lock:
            sign_in = await asyncio.to_thread(self._read)
            if sign_in != self._sign_in:  # somebody has signed in again
                self._tokens.clear()
                self._sign_in = sign_in
            token = self._tokens.get(server)
            if token is None or not self._lasts(token, good_for):
                token = await self._refresh(server, sign_in)
                self._tokens[server] = token
            if not self._lasts(token, good_for):
                raise SignInNeeded(
                    f"The sign-in of {self._person} is almost over. {HOW_TO_SIGN_IN}"
                )
            return token

    def drop(self, server: ServerName, token: Token) -> None:
        if self._tokens.get(server) == token:
            del self._tokens[server]

    def _lasts(self, token: Token, good_for: dt.timedelta) -> bool:
        return token.expires_at - self._clock.now() >= good_for

    def _read(self) -> SavedSignIn:
        try:
            return SavedSignIn.model_validate_json(self._file.read_bytes())
        except FileNotFoundError:
            problem = f"{self._person} isn't signed in for {self._client_id}."
        except (OSError, ValidationError):
            problem = f"The sign-in of {self._person} for {self._client_id} can't be read."
        raise SignInNeeded(f"{problem} {HOW_TO_SIGN_IN}")

    async def _refresh(self, server: ServerName, sign_in: SavedSignIn) -> Token:
        wanted = scopes_at(self._client_id, server)
        try:
            async with httpx2.AsyncClient(trust_env=False, timeout=10) as http:
                answer = await http.post(
                    f"{self._keycloak_url}/protocol/openid-connect/token",
                    auth=(self._client_id, self._client_secret.get_secret_value()),
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": sign_in.refresh_token.get_secret_value(),
                        # Only this server's, so that the token is no good at the other one.
                        "scope": " ".join(sorted(wanted)),
                    },
                )
                said = answer.json()
        except (httpx2.HTTPError, ValueError) as error:
            raise KeycloakUnreachable(
                f"Keycloak doesn't answer at {self._keycloak_url}."
            ) from error
        if answer.status_code >= 500:
            raise KeycloakUnreachable(f"Keycloak can't answer now ({answer.status_code}).")
        if answer.status_code != 200:
            problem = said.get("error") if isinstance(said, dict) else None
            if problem == "invalid_grant":
                raise SignInNeeded(f"The sign-in of {self._person} has ended. {HOW_TO_SIGN_IN}")
            raise SignInNeeded(
                f"Keycloak refuses {self._client_id}: {problem}. Is its secret in .env the one "
                "that Keycloak was started with?"
            )
        value = str(said.get("access_token"))
        checked = await KeycloakVerifier(server, self._issuer, self._keys).verify_token(value)
        # Keycloak leaves out a scope without a word if the person hasn't got the role for it.
        granted = set(str(said.get("scope")).split())
        for scope in sorted(wanted - granted):
            raise SignInNeeded(
                f"{self._person} can't have {scope}: that needs the role {ROLES.get(scope)} in "
                "Keycloak."
            )
        if checked is None or checked.expires_at is None:
            raise SignInNeeded(
                f"Keycloak's token for the {server} server isn't one that it would take."
            )
        actor = actor_of(checked)
        if actor.name.casefold() != self._person.casefold():
            raise SignInNeeded(f"The sign-in kept for {self._person} is of {actor.name}.")
        return Token(
            value=SecretStr(value),
            actor=actor,
            expires_at=dt.datetime.fromtimestamp(checked.expires_at, dt.UTC),
        )


def saved_sign_ins(settings: Settings, client_id: ClientId) -> Callable[[str], TokenSource]:
    """Gives the TokenSource of a person, by user name. The same one each time."""
    secret = settings.client_secret(client_id)

    @cache
    def of(person: str) -> TokenSource:
        return FileTokenSource(
            sign_in_file(settings.sign_in_folder, client_id, person),
            person,
            client_id,
            secret,
            issuer=settings.sign_in_issuer,
            keycloak_url=settings.keycloak_url,
            clock=SystemClock(),
        )

    return of
