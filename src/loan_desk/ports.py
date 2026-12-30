"""The parts that can be swapped, as Protocols.

Every implementation of one passes the same contract tests, in ``tests/contracts.py``.
"""

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.filings.redlines import Run, current_text
from loan_desk.loanbook.models import (
    Actor,
    ChangeSet,
    Decision,
    DecisionResult,
    Loan,
    LoanTerm,
    ProposedFacility,
    ProposedLine,
    SetStatus,
    TrackedTerms,
)


class Filing(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: str
    document_order: int
    title: str
    dated: dt.date


class SectionSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    section_id: str
    heading: str
    length: int  # characters of current text
    has_redlines: bool  # some of its words are marked as deleted or inserted


class Section(BaseModel):
    model_config = ConfigDict(frozen=True)

    section_id: str
    heading: str
    blocks: tuple[tuple[Run, ...], ...]  # its paragraphs, heading included, with deleted words

    @property
    def text(self) -> str:
        """The current text: words that a redline deletes are left out."""
        return "\n".join(text for runs in self.blocks if (text := current_text(runs)))


class SearchHit(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: str
    section_id: str
    text: str  # the current text of the paragraph that was found


class Clock(Protocol):
    def now(self) -> dt.datetime:
        """The time, in UTC."""
        ...


class FilingStore(Protocol):
    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        """The loan's filings in filing order. An unknown loan has none."""
        ...

    async def get_outline(self, loan_id: str, document_id: str) -> Sequence[SectionSummary]:
        """The sections of one filing, in order, without their text. An unknown filing has none."""
        ...

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        """The sections of one filing, in order. An unknown filing has none."""
        ...

    async def read_section(
        self, loan_id: str, document_id: str, section_id: str
    ) -> Section | None: ...

    async def search(
        self, loan_id: str, query: str, *, document_id: str | None = None, limit: int = 20
    ) -> Sequence[SearchHit]:
        """Paragraphs whose current text has the words, best match first."""
        ...


class ProposalBook(Protocol):
    """All of the loan book that the agent is given. Approving isn't in it."""

    async def propose_changes(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        lines: Sequence[ProposedLine],
        facilities: Sequence[ProposedFacility] = (),
    ) -> ChangeSet:
        """Save lines in the draft for one filing. Safe to repeat."""
        ...

    async def submit_change_set(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        *,
        has_no_changes: bool = False,
    ) -> ChangeSet:
        """Freeze the draft so a person can decide on it. Safe to repeat."""
        ...

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str
    ) -> ChangeSet:
        """Take back what this job proposed for one filing, before a decision and before anything
        else builds on it. Safe to repeat."""
        ...


class ApprovalBook(Protocol):
    """What a person needs to see proposals and decide on them."""

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]:
        """Proposals in filing order."""
        ...

    async def decide_change_set(self, actor: Actor, decision: Decision) -> DecisionResult:
        """The only way to write a loan term. Safe to repeat."""
        ...


class JobBook(Protocol):
    """What the worker itself does in the loan book: see what a job proposed, and take it back."""

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]: ...

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str
    ) -> ChangeSet: ...


class LoanBook(ProposalBook, ApprovalBook, Protocol):
    async def list_loans(self) -> Sequence[Loan]: ...

    async def get_tracked_terms(self, loan_id: str) -> TrackedTerms:
        """The terms to look for, and the facilities that the loan has so far."""
        ...

    async def get_terms(self, loan_id: str, as_of: dt.date) -> Sequence[LoanTerm]:
        """The approved terms on a date."""
        ...

    async def get_term_history(
        self, loan_id: str, facility_id: str, term_key: str
    ) -> Sequence[LoanTerm]:
        """Every approved value of one term, oldest first, a removal included."""
        ...


class ModelUse(BaseModel):
    """What the model used for one reply, and what that costs at API prices."""

    model_config = ConfigDict(frozen=True)

    message_id: str | None  # None for what no reply shows, such as a rounding of the total
    document_id: str
    model: str  # the one that answered
    started_at: dt.datetime
    seconds: float
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    usd: Decimal


class AgentReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    change_sets: tuple[ChangeSet, ...]


class RunLog(Protocol):
    """Hears what happens in a run while it happens. If it raises, the run stops there."""

    async def filing_started(self, document_id: str) -> None: ...

    async def filing_submitted(self, change_set: ChangeSet) -> None: ...

    async def model_used(self, use: ModelUse) -> None: ...


class AgentRunner(Protocol):
    async def run(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        *,
        log: RunLog | None = None,
        max_usd: Decimal | None = None,
    ) -> AgentReport:
        """Read every filing of the loan and submit one change set for each. Safe to repeat.

        ``max_usd`` stops the run once the model has cost that much.
        """
        ...


class JobQueue(Protocol):
    """Work for the worker. An entry is written with the caller's own transaction, so it is there
    exactly when the change that it belongs to is."""

    async def put_run(self, conn: AsyncConnection, job_id: UUID) -> None:
        """Have a worker run the job."""
        ...

    async def put_withdrawal(self, conn: AsyncConnection, job_id: UUID) -> None:
        """Have a worker take back what a cancelled job proposed."""
        ...
