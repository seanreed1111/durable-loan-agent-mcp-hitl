"""Tokens for tests, without a file or a refresh."""

import datetime as dt

from pydantic import SecretStr

from loan_desk.auth.scopes import RESOURCES, ServerName
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Token, TokenSource
from tests.support import ALICE, ZOE
from tests.support.fake_keycloak import fake_keycloak


class SignedIn:
    """A TokenSource for one person. With ``scopes``, the tokens hold those and no others."""

    def __init__(self, actor: Actor, scopes: frozenset[str] | None = None) -> None:
        self._actor = actor
        self._scopes = scopes

    async def token(
        self, server: ServerName, *, good_for: dt.timedelta = dt.timedelta(minutes=1)
    ) -> Token:
        return _token(self._actor, server, self._scopes)

    def drop(self, server: ServerName, token: Token) -> None:
        pass  # each one is new anyway


def sign_ins(name: str) -> TokenSource:
    """An analyst's TokenSource by name, as ``saved_sign_ins`` gives it to the worker."""
    return SignedIn({"alice": ALICE, "zoe": ZOE}[name.casefold()])


def tokens_of(actor: Actor) -> dict[ServerName, Token]:
    """For both servers."""
    return {server: _token(actor, server) for server in RESOURCES}


def _token(actor: Actor, server: ServerName, scopes: frozenset[str] | None = None) -> Token:
    return Token(
        value=SecretStr(fake_keycloak().token_for(actor, server, scopes)),
        actor=actor,
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=30),
    )
