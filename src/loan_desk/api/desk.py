"""What the endpoints work with, put together once at start-up."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.api.reception import Reception
from loan_desk.api.session import Session, Sessions
from loan_desk.auth.oauth_apps import AGENT_TOKENS_LAST
from loan_desk.auth.scopes import RESOURCES
from loan_desk.jobs.decisions import StoredDecision
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.spend import SpendLimits
from loan_desk.loanbook.models import Actor
from loan_desk.ports import (
    ApprovalBook,
    Filing,
    JobQueue,
    RoleMissing,
    SignInNeeded,
    TokenSource,
)


class LoanFinder(Protocol):
    """All that the API needs to know about filings: whether a loan has any."""

    async def list_filings(self, loan_id: str) -> Sequence[Filing]: ...


@dataclass(frozen=True)
class Approvals:
    """The loan book, as one person in one browser can use it."""

    reads: ApprovalBook  # for anybody who has signed in
    decides: ApprovalBook  # raises RoleMissing for somebody who isn't an approver
    to_decide: TokenSource  # so does this one, without asking the loan book


@dataclass(frozen=True)
class Desk:
    url: str  # the one address at which people sign in
    engine: AsyncEngine  # signed in as desk_api
    queue: JobQueue
    limits: SpendLimits
    sessions: Sessions
    reception: Reception
    filings: Callable[[Actor], LoanFinder]
    is_still_known: Callable[[Session], Awaitable[bool]]  # whether Keycloak stands by a session
    agent_sign_ins: Callable[[Actor], TokenSource]  # what each person has let the agent do
    approvals: Callable[[Session], Approvals]
    allows_self_approval: bool = False  # the loan book decides. This is only for what is shown
    faults: Faults | None = None

    async def session_of(self, cookie: str | None) -> Session | None:
        """Who a request with this cookie is from."""
        session = await self.sessions.find(cookie)
        return session if session and await self.is_still_known(session) else None

    async def may_approve(self, session: Session) -> bool:
        """What Keycloak says about their role. It is asked again every half hour."""
        try:
            await self.approvals(session).to_decide.token("loanbook")
        except RoleMissing:
            return False
        return True

    async def book_for(self, stored: StoredDecision) -> ApprovalBook:
        """To deliver a decision later, with a sign-in of the person who made it."""
        while session := await self.sessions.find_for(stored.subject, stored.session_key):
            if await self.is_still_known(session):
                return self.approvals(session).decides
            # That one has ended at Keycloak, so it is gone here too by now. They may have another.
        raise SignInNeeded(f"{stored.name} has to sign in again.")

    async def check_is_analyst(self, session: Session) -> None:
        """By what Keycloak says about their role. It is asked again every half hour. Raises
        RoleMissing or SignInNeeded."""
        if session.is_analyst is False:
            raise RoleMissing(
                f"Answering takes the role analyst, which {session.name} doesn't have."
            )
        await self.agent_sign_ins(session.person).token("loanbook")

    async def check_agent_can_work(self, session: Session) -> None:
        """For this person, and for long enough to go through a filing. Raises RoleMissing or
        SignInNeeded. A job would otherwise start only to wait for a sign-in."""
        if session.is_analyst is False:
            raise RoleMissing(
                f"{session.name} can't have the agent work: that needs the role analyst in "
                "Keycloak."
            )
        source = self.agent_sign_ins(session.person)
        for server in RESOURCES:
            await source.token(server, good_for=AGENT_TOKENS_LAST)
