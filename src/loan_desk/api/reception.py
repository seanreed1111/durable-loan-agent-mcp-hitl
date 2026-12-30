"""Lets people in and out: the steps of a sign-in, in the order in which the browser goes through.

1. Keycloak says who the person is (``auth/login.py``). They get a session, and with it a sign-in
   of ``desk-web``, which is what they decide with.
2. Keycloak gives ``desk-agent`` a sign-in of the same person for the loan book, and then one for
   the filings. The person has just given their password, so they don't see these two steps.
3. The jobs that waited for this go on.

Somebody who isn't an analyst stops after the first part of step 2: the agent can't work for them.
"""

from collections.abc import Mapping
from dataclasses import dataclass

import structlog
from mcp.client.oauth import (
    AuthorizationFailedError,
    AuthorizationRequiredError,
    OAuthApp,
    OAuthError,
    OAuthUnavailableError,
    UserAuth,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.api.session import Session, Sessions
from loan_desk.auth.login import Login, SignInRefused
from loan_desk.auth.oauth_apps import ROLE_MISSING, SERVER_AT, SOMEBODY_ELSE
from loan_desk.auth.oauth_store import PostgresOAuthStore
from loan_desk.auth.scopes import RESOURCES, ServerName
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.jobs.sign_ins import say_goodbye, welcome_back
from loan_desk.ports import JobQueue

logger = structlog.get_logger()

FOR_THE_AGENT: tuple[ServerName, ...] = ("loanbook", "filings")  # the one that needs a role first


@dataclass(frozen=True)
class LetIn:
    cookie: str
    next_address: str  # at Keycloak


@dataclass(frozen=True)
class AskAgain:
    """Keycloak still remembered the person, but not for much longer. That sign-in is ended now,
    and the next one asks for the password."""

    address: str
    cookie: str


@dataclass(frozen=True)
class Reception:
    engine: AsyncEngine
    queue: JobQueue
    sessions: Sessions
    login: Login
    web: OAuthApp
    agent: OAuthApp
    stores: tuple[PostgresOAuthStore, ...]

    async def let_in(
        self, pending_cookie: str | None, query: Mapping[str, str], old_cookie: str | None
    ) -> LetIn | AskAgain:
        """The browser is back from Keycloak with an answer. Raises SignInRefused."""
        pending = self.login.pending(pending_cookie)
        new = await self.login.finish(pending, query)
        if new.is_nearly_over and not pending.is_second_try:
            assert new.tokens.refresh_token is not None
            await self.login.end(new.tokens.refresh_token)
            return AskAgain(*self.login.begin(is_second_try=True))
        await self._tidy()
        if old := await self.sessions.find(old_cookie):
            await self._leave(old, unless=_keycloak_session(new.tokens.extra))
        cookie, session = await self.sessions.begin(new.person, new.ends)
        await self._web_sign_in(session).set_tokens(new.tokens)
        logger.info("signed_in", subject=session.subject)
        return LetIn(cookie, await self._ask_for_agent(session, FOR_THE_AGENT[0]))

    async def let_agent_in(self, session: Session, callback_url: str) -> str | None:
        """The browser is back from one of the steps for the agent. Gives the address of the next
        one, or None after the last. Raises SignInRefused."""
        try:
            done = await self.agent.finish_authorization(
                callback_url, user_id=session.subject, session_id=session.session_key
            )
        except OAuthUnavailableError as error:
            if error.reason == "store_failed" and error.__cause__ is not None:
                raise error.__cause__ from None  # it's Postgres that is away, not Keycloak
            raise KeycloakUnreachable("Keycloak doesn't answer now.") from error
        except AuthorizationFailedError as error:
            # The code can't be used again after that, so the SDK says that the sign-in failed.
            if isinstance(error.__cause__, OAuthUnavailableError):
                raise KeycloakUnreachable("Keycloak doesn't answer now.") from error
            logger.info("agent_not_let_in", subject=session.subject, reason=error.reason)
            if error.reason == ROLE_MISSING:
                await self._forget_agent(session)
                await self.sessions.set_analyst(session, False)
                return None
            if error.reason == SOMEBODY_ELSE:
                raise SignInRefused(
                    f"You are signed in here as {session.name}, and at Keycloak as somebody else."
                ) from error
            if error.error_code in ("invalid_client", "unauthorized_client"):
                raise KeycloakRefuses(
                    "Keycloak refuses desk-agent. Is its secret in .env the one that Keycloak was "
                    "started with?"
                ) from error
            raise SignInRefused("The agent didn't get its part of the sign-in.") from error
        place = FOR_THE_AGENT.index(SERVER_AT[done.server_url])
        if place + 1 < len(FOR_THE_AGENT):
            return await self._ask_for_agent(session, FOR_THE_AGENT[place + 1])
        await self.sessions.set_analyst(session, True)
        resumed = await welcome_back(self.engine, self.queue, session.person)
        logger.info("agent_let_in", subject=session.subject, resumed=[str(job) for job in resumed])
        return None

    async def sign_out(self, session: Session) -> bool:
        """This browser is out at once. Then the sign-in ends at Keycloak as well, and with it the
        agent's part of it. Gives False if Keycloak couldn't be told."""
        logger.info("signed_out", subject=session.subject)
        return await self._leave(session)

    async def is_still_known(self, session: Session) -> bool:
        """Whether Keycloak still stands by this sign-in. It is asked when the token of
        ``desk-web`` runs out, so every half hour. If not, the session ends here too."""
        sign_in = self._web_sign_in(session)
        try:
            tokens = await sign_in.get_tokens()
            if tokens is None or tokens.expires_soon:
                await sign_in.refresh()
        except AuthorizationRequiredError:
            logger.info("session_ended", subject=session.subject, reason="ended at Keycloak")
            await self._leave(session)
            return False
        except OAuthUnavailableError as error:
            if error.reason == "store_failed" and error.__cause__ is not None:
                raise error.__cause__ from None
            logger.warning("cannot_ask_keycloak", subject=session.subject)
        except (
            OAuthError
        ) as error:  # the desk's own secret is wrong, which isn't the person's fault
            logger.warning("keycloak_refuses", problem=error.error_code or error.reason)
        return True

    async def _leave(self, session: Session, *, unless: str | None = None) -> bool:
        """``unless`` names a sign-in at Keycloak that has to go on."""
        await self.sessions.end(session)
        web = self._web_sign_in(session)
        tokens = await web.get_tokens()
        await web.delete_tokens(revoke=False)
        if tokens is None or tokens.refresh_token is None:
            return False
        ended = _keycloak_session(tokens.extra)
        if ended == unless:
            return True
        # The agent may be working with a newer sign-in of the same person, in another browser.
        await self._forget_agent(session, only=ended)
        try:
            await self.login.end(tokens.refresh_token)
        except (KeycloakUnreachable, KeycloakRefuses) as error:
            logger.warning("keycloak_not_told", subject=session.subject, problem=str(error))
            return False
        return True

    async def _forget_agent(self, session: Session, *, only: str | None = None) -> None:
        for server in FOR_THE_AGENT:
            sign_in = self._agent_sign_in(session, server)
            kept = await sign_in.get_tokens()
            if kept and only in (None, _keycloak_session(kept.extra)):
                await sign_in.delete_tokens(revoke=False)
                await say_goodbye(self.engine, session.subject)

    async def _ask_for_agent(self, session: Session, server: ServerName) -> str:
        sign_in = self._agent_sign_in(session, server)
        return (await sign_in.start_authorization(session_id=session.session_key)).url

    async def _tidy(self) -> None:
        for session in await self.sessions.expired():
            await self._web_sign_in(session).delete_tokens(revoke=False)
            await self.sessions.end(session)
        for store in self.stores:
            await store.forget_expired()

    def _web_sign_in(self, session: Session) -> UserAuth:
        """One for each browser, so that signing out in one of them ends the right one."""
        return self.web.auth(
            RESOURCES["loanbook"], user_id=session.subject, account=session.session_key
        )

    def _agent_sign_in(self, session: Session, server: ServerName) -> UserAuth:
        return self.agent.auth(RESOURCES[server], user_id=session.subject)


def _keycloak_session(extra: Mapping[str, object]) -> str | None:
    """Keycloak's id of the sign-in that a token came from."""
    found = extra.get("session_state")
    return found if isinstance(found, str) else None
