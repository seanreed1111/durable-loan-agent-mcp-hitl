"""The parts that can be swapped, as Protocols.

Every implementation of one passes the same contract tests, in ``tests/contracts.py``.
"""

import datetime as dt
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, NamedTuple, Protocol
from uuid import UUID

from claude_agent_sdk import SessionStore
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.agent.memory import NewNote, Note
from loan_desk.audit.log import Event
from loan_desk.auth.scopes import ServerName
from loan_desk.filings.redlines import Run, current_text
from loan_desk.jobs.questions import FacilityChoice, Form, Question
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


class AuditLog(Protocol):
    async def append(self, event: Event) -> None:
        """Add a row for good. If this raises, the call that it is about has to fail."""
        ...


class Clock(Protocol):
    def now(self) -> dt.datetime:
        """The time, in UTC."""
        ...


class SignInNeeded(Exception):
    """There is no token to be had until a person signs in."""


class RoleMissing(Exception):
    """Keycloak doesn't let this person do that. Signing in again wouldn't change it."""


@dataclass(frozen=True)
class Token:
    """Lets its holder call one server, as one person, for a while."""

    value: SecretStr
    actor: Actor
    expires_at: dt.datetime


class TokenSource(Protocol):
    """The sign-in of one person, through one program."""

    async def token(
        self, server: ServerName, *, good_for: dt.timedelta = dt.timedelta(minutes=1)
    ) -> Token:
        """A token for one server that lasts at least this long. Raises SignInNeeded."""
        ...

    def drop(self, server: ServerName, token: Token) -> None:
        """This server has refused this token, so don't give it out again."""
        ...


class FilingList(Protocol):
    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        """The loan's filings in filing order. An unknown loan has none."""
        ...


class JobFilings(FilingList, Protocol):
    """What the worker itself needs to know about filings."""

    async def has_quote(self, loan_id: str, document_id: str, section_id: str, quote: str) -> bool:
        """Does this section say these words now? Deleted ones don't count."""
        ...


class FilingStore(JobFilings, Protocol):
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
    """All of the loan book that the agent is given. Approving isn't in it.

    ``epoch`` is the number of the run that a call belongs to. Once a job has a newer run, calls
    with an older number are refused as superseded. A caller that isn't a job's worker has no
    number, which counts as 0.
    """

    async def propose_changes(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        lines: Sequence[ProposedLine],
        facilities: Sequence[ProposedFacility] = (),
        *,
        epoch: int = 0,
    ) -> ChangeSet:
        """Save lines in the draft for one filing. Safe to repeat.

        Where part of an earlier proposal has to be done again, this begins a new one, with the
        lines that are still good."""
        ...

    async def submit_change_set(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        *,
        has_no_changes: bool = False,
        epoch: int = 0,
    ) -> ChangeSet:
        """Freeze the draft so a person can decide on it. Safe to repeat.

        With ``has_no_changes``, the filing changes nothing, or there is nothing better to propose
        for what has to be done again."""
        ...

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str, *, epoch: int = 0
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

    async def renew_change_set(self, actor: Actor, change_set_id: UUID) -> ChangeSet:
        """Give a proposal that has run out new time for a decision. Safe to repeat."""
        ...


class JobBook(Protocol):
    """What the worker itself does in the loan book: see what a job proposed, and take it back."""

    async def get_tracked_terms(self, loan_id: str) -> TrackedTerms:
        """The facilities that a person can choose from are in it."""
        ...

    async def start_run(self, actor: Actor, job_id: UUID, loan_id: str, epoch: int) -> None:
        """Say that a run of the job begins. From then on, every older one is refused. Safe to
        repeat."""
        ...

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]: ...

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str, *, epoch: int = 0
    ) -> ChangeSet: ...


class LoanBook(ProposalBook, ApprovalBook, Protocol):
    async def start_run(self, actor: Actor, job_id: UUID, loan_id: str, epoch: int) -> None:
        """See JobBook."""
        ...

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


@dataclass(frozen=True)
class JobRun:
    """One run of a job, by one worker, for the person who started the job."""

    actor: Actor
    job_id: UUID
    loan_id: str
    epoch: int = 0  # 0 for a run that no worker has claimed, as in the demo


class Session(NamedTuple):
    """A conversation of the agent."""

    session_id: UUID
    is_resumed: bool


class Step(BaseModel):
    """How far a job is with one filing."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    state: Literal["pending", "running", "blocked", "done"]  # blocked until a person has answered
    attempts: int = 0  # tries that have begun
    problem: str | None = None  # how the last try ended, if it didn't finish
    change_set_id: UUID | None = None  # what the loan book had when the step was done
    changes: int | None = None


@dataclass(frozen=True)
class FilingTask:
    """What the agent has to do in one go."""

    run: JobRun
    filing: Filing
    session: Session
    job_state: str  # where the job stands, in words
    problem: str | None = None  # why the last try at this filing didn't finish
    is_first_try: bool = True
    redo: str | None = None  # what to do again, in words, if it was done before


class NotFinished(Exception):
    """The filing can't be marked as done yet. The message tells the agent what is missing."""


class CannotAsk(Exception):
    """This question isn't put to a person. The message tells the agent why."""


class Checkpoint(Protocol):
    """What the agent can ask of the job itself."""

    async def why_not_propose(self, document_id: str) -> str | None:
        """Why the agent must not propose, submit or withdraw anything for this filing now, in words
        for the agent: a person is asked about it. Once the agent has asked in this try, that goes
        for every filing, because it has to stop."""
        ...

    async def ask_person(self, document_id: str, question: Question) -> str:
        """Put a question to a person, or give the answer if they have answered it before. Safe to
        repeat.

        Raises CannotAsk.
        """
        ...

    async def job_state(self) -> str:
        """Which filing the agent is working on, what to do about it now, and where the job stands.
        All that somebody who knows nothing of the conversation needs in order to go on."""
        ...

    async def save_note(self, note: NewNote) -> str:
        """Keep a note of the agent for the rest of the job. Safe to repeat. Raises CannotNote."""
        ...

    async def finish_filing(self, document_id: str) -> str:
        """Mark a filing as done, if the loan book has a proposal for it. Safe to repeat.

        Raises NotFinished.
        """
        ...


class RunLog(Protocol):
    """Hears what happens in a run while it happens. If it raises, the run stops there."""

    @property
    def transcripts(self) -> SessionStore:
        """Where the conversation is kept, for a run that resumes it."""
        ...

    async def model_used(self, use: ModelUse) -> None: ...

    async def forget_session(self) -> None:
        """The conversation can't be resumed, so the next try starts a new one."""
        ...


class JobRecord(RunLog, Protocol):
    """A job's progress, kept so that another run can go on with it."""

    async def plan(self, filings: Sequence[Filing]) -> None:
        """Have a step for each of these. The steps that are there stay as they are."""
        ...

    async def steps(self) -> Sequence[Step]:
        """In filing order."""
        ...

    async def usd_left(self, document_id: str) -> Decimal | None:
        """What the next try may cost, or None if the model is free. Raises SpendLimitReached."""
        ...

    async def begin(self, document_id: str, attempt: int) -> Session:
        """Begin a try, and say which conversation to hold it in."""
        ...

    async def reopen(self, document_id: str, reason: str) -> None:
        """This filing was done, and has to be done again for a good reason. So it gets all of its
        tries back."""
        ...

    async def start_over(self, *, keep: Collection[str]) -> None:
        """Forget what earlier runs have done: the conversation, the notes, and how far every filing
        is that isn't in ``keep``. Their tries stay counted, and so do a person's answers."""
        ...

    async def note_problem(self, document_id: str, problem: str) -> None:
        """This filing still has to be done, and why. It may have been done before."""
        ...

    async def finish(self, change_set: ChangeSet) -> None:
        """The checkpoint: this filing is done. Safe to repeat, also with a newer proposal. Nobody
        has to answer a question about it any more."""
        ...

    async def ask(
        self, document_id: str, question: Question, facilities: Sequence[FacilityChoice]
    ) -> Form:
        """Have this filing wait for a person's answer. If somebody has answered the same question
        about this loan before, it doesn't wait, and this gives the answer. Safe to repeat.

        Raises CannotAsk."""
        ...

    async def forms(self) -> Sequence[Form]:
        """The job's open questions, and the answers about its loan, the newest last."""
        ...

    async def save_note(self, document_id: str, note: NewNote) -> None:
        """Keep a note for this job. One with the same key is replaced. Safe to repeat.

        Raises CannotNote."""
        ...

    async def notes(self) -> Sequence[Note]:
        """Of this job alone, the oldest first."""
        ...

    async def drop(self, document_id: str) -> None:
        """Another job has settled this filing, so there is nothing to do for it."""
        ...


class AgentRunner(Protocol):
    async def work_on(
        self,
        task: FilingTask,
        checkpoint: Checkpoint,
        log: RunLog,
        *,
        max_usd: Decimal | None = None,
    ) -> str:
        """Have the agent read one filing, propose what it changes and finish it.

        Gives the last thing that the agent said, also if it stopped too early. Safe to repeat.
        ``max_usd`` stops it once the model has cost that much.
        """
        ...


class Deliveries(NamedTuple):
    """The jobs that have an entry in the queue."""

    waiting: Collection[UUID]  # a worker will take it
    in_hand: Collection[UUID]  # a worker that shows signs of life has it
    lost: Collection[UUID]  # the worker that had it is gone


class JobQueue(Protocol):
    """Work for the worker. An entry is written with the caller's own transaction, so it is there
    exactly when the change that it belongs to is."""

    async def put_run(self, conn: AsyncConnection, job_id: UUID) -> None:
        """Have a worker run the job."""
        ...

    async def put_withdrawal(self, conn: AsyncConnection, job_id: UUID) -> None:
        """Have a worker take back what a cancelled job proposed."""
        ...

    async def runs(self, conn: AsyncConnection, *, silent_after: float) -> Deliveries:
        """The entries for running a job. A worker is gone when it has shown no sign of life for
        ``silent_after`` seconds."""
        ...

    async def withdrawals(self, conn: AsyncConnection, *, silent_after: float) -> Deliveries:
        """The entries for taking proposals back."""
        ...

    async def close_lost(self, conn: AsyncConnection, job_id: UUID, *, silent_after: float) -> None:
        """Close the entries that a worker which is gone has left open for a job."""
        ...
