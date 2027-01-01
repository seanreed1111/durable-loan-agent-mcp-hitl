"""The desk's two programs at Keycloak, and the tokens that people give them.

``desk-agent`` is what the agent works through, and ``desk-web`` what a person decides through. Each
is an ``OAuthApp`` of the MCP SDK with a store of its own. The SDK sends people to Keycloak, keeps
the tokens and renews them. This file adds what the desk wants to be sure of:

- A sign-in is only kept if Keycloak's token names the person who asked for it. In a browser where
  two people have signed in, Keycloak can answer for the other one.
- A sign-in for the agent is only kept if it allows all that the agent needs.
- Every token is checked as the servers would, before anybody uses it.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlsplit

import httpx2
from mcp.client.oauth import (
    AuthorizationFailedError,
    AuthorizationRequiredError,
    AuthorizationServerMetadata,
    OAuthApp,
    OAuthError,
    OAuthSteps,
    OAuthStore,
    OAuthUnavailableError,
    PendingAuthorization,
    RegisteredClient,
    ServerSettings,
    StepContext,
    Tokens,
)
from mcp.server.auth.provider import AccessToken
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.auth.oauth_store import PostgresOAuthStore, Table
from loan_desk.auth.scopes import RESOURCES, ROLES, ClientId, Scope, ServerName, scopes_at
from loan_desk.auth.verifier import (
    KeycloakRefuses,
    KeycloakUnreachable,
    KeycloakVerifier,
    SigningKeys,
    actor_of,
)
from loan_desk.clock import SystemClock
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Clock, RoleMissing, SignInNeeded, Token, TokenSource
from loan_desk.settings import Settings

# Claude Code gets its tokens when it starts and can't renew them. So they have to outlast the
# longest try at a filing, STOP_AFTER_SECONDS in jobs/filing_loop.py.
AGENT_TOKENS_LAST = dt.timedelta(minutes=21)

SERVER_AT: dict[str, ServerName] = {url: name for name, url in RESOURCES.items()}
TABLES: dict[ClientId, Table] = {
    "desk-agent": "agent_oauth_values",
    "desk-web": "web_oauth_values",
}


class _ToKeycloak(httpx2.AsyncHTTPTransport):
    """Every address of Keycloak has the name that is in the tokens. A program reaches it by another
    one: as 127.0.0.1, or by its name in Compose."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(trust_env=False)
        self._named = urlsplit(settings.sign_in_issuer).netloc
        self._host, self._port = settings.keycloak_host, settings.keycloak_port

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.netloc.decode() != self._named:
            raise httpx2.UnsupportedProtocol("This client only talks to Keycloak.")
        request.url = request.url.copy_with(host=self._host, port=self._port)
        return await super().handle_async_request(request)


class _ChecksWhoItIs(OAuthSteps):
    """What an override raises here keeps the SDK from storing the tokens."""

    def __init__(self, client_id: ClientId, issuer: str, keys: SigningKeys) -> None:
        self._client_id: ClientId = client_id
        self._issuer = issuer
        self._keys = keys

    async def finish_authorization(
        self,
        ctx: StepContext,
        pending: PendingAuthorization,
        callback_url: str,
        /,
        **params: str | None,
    ) -> Tokens:
        tokens = await super().finish_authorization(ctx, pending, callback_url, **params)
        server = SERVER_AT[ctx.server_url]
        try:
            verifier = KeycloakVerifier(server, self._issuer, self._keys)
            checked = await verifier.verify_token(tokens.access_token)
        except KeycloakUnreachable as error:
            raise OAuthUnavailableError(str(error)) from error
        if checked is None:
            raise AuthorizationFailedError(
                f"Keycloak's token for the {server} server isn't one that it would take."
            )
        if checked.subject != ctx.user_id:
            raise AuthorizationFailedError(
                f"Keycloak has signed in {actor_of(checked).name}, which is somebody else.",
                reason=SOMEBODY_ELSE,
            )
        if missing := scopes_at(self._client_id, server) - set(checked.scopes):
            raise AuthorizationFailedError(
                f"Keycloak doesn't allow {', '.join(sorted(missing))}.", reason=ROLE_MISSING
            )
        return tokens


SOMEBODY_ELSE, ROLE_MISSING = "somebody_else", "role_missing"


def keycloak_client(settings: Settings, client_id: ClientId) -> RegisteredClient:
    """What the SDK would otherwise have to ask Keycloak for. It is always the same."""
    endpoint = f"{settings.sign_in_issuer}/protocol/openid-connect"
    return RegisteredClient(
        issuer=settings.sign_in_issuer,
        client_id=client_id,
        client_secret=settings.client_secret(client_id).get_secret_value(),
        token_endpoint_auth_method="client_secret_basic",
        metadata=AuthorizationServerMetadata(
            issuer=settings.sign_in_issuer,
            authorization_endpoint=f"{endpoint}/auth",
            token_endpoint=f"{endpoint}/token",
            code_challenge_methods_supported=("S256",),
            authorization_response_iss_parameter_supported=True,
        ),
    )


def oauth_app(
    settings: Settings, client_id: ClientId, store: OAuthStore, keys: SigningKeys
) -> OAuthApp:
    client = keycloak_client(settings, client_id)
    return OAuthApp(
        "Loan amendment desk",
        store=store,
        redirect_uri=f"{settings.desk_url}/oauth/{{issuer_hash}}/callback",
        server_settings={
            url: ServerSettings(client=client, scopes=sorted(scopes_at(client_id, server)))
            for server, url in RESOURCES.items()
        },
        steps=_ChecksWhoItIs(client_id, settings.sign_in_issuer, keys),
        http_client_factory=lambda: httpx2.AsyncClient(
            trust_env=False, transport=_ToKeycloak(settings)
        ),
    )


class StoredTokenSource:
    """A TokenSource for one person and one program, from what is kept in the database.

    ``account`` tells apart the browsers in which a person has signed in. The agent has only one
    sign-in for each person, the newest. ``needs`` is what a token has to allow. By default that is
    everything that the program can ask for.
    """

    def __init__(
        self,
        app: OAuthApp,
        person: Actor,
        client_id: ClientId,
        settings: Settings,
        keys: SigningKeys,
        clock: Clock,
        *,
        account: str | None = None,
        needs: frozenset[Scope] | None = None,
    ) -> None:
        self._app = app
        self._needs = needs
        self._person = person
        self._client_id: ClientId = client_id
        self._issuer = settings.sign_in_issuer
        self._how = f"Sign in again at {settings.desk_url}"
        self._keys = keys
        self._clock = clock
        self._account = account
        self._refused: set[str] = set()

    async def token(
        self, server: ServerName, *, good_for: dt.timedelta = dt.timedelta(minutes=1)
    ) -> Token:
        try:
            tokens, checked = await self._good_tokens(server, good_for)
        except AuthorizationRequiredError as error:
            is_new = error.reason == "no_tokens"
            problem = (
                f"{self._person.name} isn't signed in for {self._client_id}."
                if is_new
                else f"The sign-in of {self._person.name} has ended."
            )
            raise SignInNeeded(f"{problem} {self._how}") from error
        except OAuthUnavailableError as error:
            if error.reason == "store_failed" and error.__cause__ is not None:
                raise error.__cause__ from None  # it's Postgres that is away, not Keycloak
            raise KeycloakUnreachable(
                f"Keycloak doesn't answer now, so {self._person.name}'s sign-in can't be renewed."
            ) from error
        except OAuthError as error:
            raise KeycloakRefuses(
                f"Keycloak refuses {self._client_id}: {error.error_code or error.reason}. Is its "
                "secret in .env the one that Keycloak was started with?"
            ) from error
        actor = actor_of(checked)
        if actor.subject != self._person.subject:
            raise SignInNeeded(f"The sign-in kept for {self._person.name} is of {actor.name}.")
        needs = scopes_at(self._client_id, server) if self._needs is None else self._needs
        for scope in sorted(needs - set(checked.scopes)):
            raise RoleMissing(
                f"{actor.name} can't have {scope}: that needs the role {ROLES.get(scope)} in "
                "Keycloak."
            )
        assert checked.expires_at is not None
        token = Token(
            value=SecretStr(tokens.access_token),
            actor=actor,
            expires_at=dt.datetime.fromtimestamp(checked.expires_at, dt.UTC),
        )
        if not self._lasts(token, good_for):
            raise SignInNeeded(f"The sign-in of {actor.name} is almost over. {self._how}")
        return token

    def drop(self, server: ServerName, token: Token) -> None:
        self._refused.add(token.value.get_secret_value())

    def _lasts(self, token: Token, good_for: dt.timedelta) -> bool:
        return token.expires_at - self._clock.now() >= good_for

    async def _good_tokens(
        self, server: ServerName, good_for: dt.timedelta
    ) -> tuple[Tokens, AccessToken]:
        """The ones that are kept, if they last long enough, and new ones if not."""
        auth = self._app.auth(
            RESOURCES[server], user_id=self._person.subject, account=self._account
        )
        verifier = KeycloakVerifier(server, self._issuer, self._keys)
        tokens = await auth.get_tokens()
        if tokens is not None and tokens.access_token not in self._refused:
            ends = dt.datetime.fromtimestamp(tokens.expires_at or 0, dt.UTC)
            if ends - self._clock.now() >= good_for:
                checked = await verifier.verify_token(tokens.access_token)
                if checked is not None:
                    return tokens, checked
        tokens = await auth.refresh()
        checked = await verifier.verify_token(tokens.access_token)
        if checked is None:
            raise AuthorizationRequiredError(reason="token_not_good")
        return tokens, checked


@dataclass(frozen=True)
class SignIns:
    """One program, and what people have let it do."""

    app: OAuthApp
    store: PostgresOAuthStore
    of: Callable[[Actor], TokenSource]  # the same one each time


def sign_ins_of(
    settings: Settings,
    client_id: ClientId,
    engine: AsyncEngine,
    keys: SigningKeys | None = None,
    *,
    account: str | None = None,
) -> SignIns:
    """``engine`` is signed in as a role that has a right to the program's table."""
    keys = keys or SigningKeys(settings.keycloak_url, SystemClock())
    store = PostgresOAuthStore(engine, TABLES[client_id], settings.tokens_key(client_id))
    app = oauth_app(settings, client_id, store, keys)

    @cache
    def source(subject: str, name: str) -> TokenSource:
        person = Actor(subject=subject, name=name, client_id=client_id)
        return StoredTokenSource(
            app, person, client_id, settings, keys, SystemClock(), account=account
        )

    return SignIns(app, store, lambda person: source(person.subject, person.name))
