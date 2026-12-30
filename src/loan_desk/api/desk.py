"""What the endpoints work with, put together once at start-up."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.jobs.spend import SpendLimits
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Filing, JobQueue


def typed_person(name: str) -> Actor:
    """Somebody whose name is only typed. The job API goes by this until phase 7 brings a page to
    sign in on. The MCP servers don't: there, the same person needs a real sign-in."""
    return Actor(subject=f"typed:{name.casefold()}", name=name, client_id="desk-api")


class LoanFinder(Protocol):
    """All that the API needs to know about filings: whether a loan has any."""

    async def list_filings(self, loan_id: str) -> Sequence[Filing]: ...


@dataclass(frozen=True)
class Desk:
    engine: AsyncEngine  # signed in as desk_api
    queue: JobQueue
    limits: SpendLimits
    filings: LoanFinder
    person: Actor  # who every request is from, until phase 7
