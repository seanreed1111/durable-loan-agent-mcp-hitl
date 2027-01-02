"""What the agent has proposed, and what people do about it: decide, or renew what ran out.

Everybody who has signed in can read it. Deciding takes the role ``approver``. The loan book is
asked with the person's own sign-in and is the judge of everything. What is checked here as well is
only there to say so early, apart from two things that the loan book can't know: that the job has
been cancelled or has failed, and when the decision was sent.

Which loans there are, this program only knows from its jobs.
"""

from collections.abc import Sequence
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from loan_desk.api.desk import Desk
from loan_desk.api.session import Session, SignedIn, signed_in
from loan_desk.jobs.decisions import (
    NOT_YET,
    StoredDecision,
    check_job_goes_on,
    deliver,
    in_words,
    last_refusal,
    lock_job_of,
    on_their_way,
    store,
)
from loan_desk.jobs.forms import waiting_for_answers
from loan_desk.jobs.model_routes import FirstLookNote, first_looks_of
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    ChangeSet,
    Decision,
    DecisionResult,
    LineDecision,
    RefusalCode,
    Refused,
    SetStatus,
    Sha256,
)
from loan_desk.loanbook.values import TermValue

router = APIRouter(prefix="/change-sets", tags=["proposals"], dependencies=[Depends(signed_in)])

REFUSED: dict[RefusalCode, int] = {
    "not_found": 404,
    "self_approval": 403,
    "decision_incomplete": 422,
    "out_of_order": 422,
}


def status_of(refused: Refused) -> int:
    return REFUSED.get(refused.code, 409)


class NotRecordedYet(Exception):
    """The decision is stored, and will be recorded without another word from the person."""


class NewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload_sha256: Sha256 = Field(
        description="From the proposal as you saw it. If it isn't the same one any more, the "
        "decision is refused.",
    )
    lines: list[LineDecision] = Field(
        max_length=1000, description="One for each line of the proposal."
    )


class OpenDecision(BaseModel):
    """A decision that the loan book hasn't recorded yet."""

    decided_by: str
    decided_by_id: str
    problem: str | None


class EarlierTry(BaseModel):
    """What a person said about the same term the last time."""

    change_id: UUID = Field(description="The line of this proposal that tries again.")
    rejected_value: TermValue
    reject_reason: str
    rejected_by: str


class Proposal(BaseModel):
    """A proposal, and what the person who asks can do about it."""

    change_set: ChangeSet
    can_decide: bool
    why_not: str | None
    can_renew: bool
    on_their_way: Sequence[OpenDecision]
    not_recorded: str | None = Field(
        description="Why the last decision that you sent wasn't recorded, if it came to that later."
    )
    earlier_tries: Sequence[EarlierTry]
    newer: UUID | None = Field(description="What the agent proposed for the same filing since.")
    first_look: FirstLookNote | None = Field(
        description="If a cheaper model went through this filing first: its name, the sections "
        "that the agent was told to read, and those that were left out."
    )


def _desk(request: Request) -> Desk:
    return request.app.state.desk


# --- What a person can do, here and on the pages ----------------------------------------


async def all_proposals(desk: Desk, session: Session) -> Sequence[ChangeSet]:
    """Of every loan that has had a job, in filing order."""
    async with desk.engine.connect() as conn:
        loans = await conn.scalars(text("SELECT DISTINCT loan_id FROM desk.jobs ORDER BY loan_id"))
    book = desk.approvals(session).reads
    return [
        change_set for loan_id in loans.all() for change_set in await book.get_change_sets(loan_id)
    ]


def _pick(change_sets: Sequence[ChangeSet], change_set_id: UUID) -> ChangeSet:
    for change_set in change_sets:
        if change_set.change_set_id == change_set_id:
            return change_set
    raise Refused("not_found", "There is no such proposal.")


async def find_proposal(desk: Desk, session: Session, change_set_id: UUID) -> ChangeSet:
    return _pick(await all_proposals(desk, session), change_set_id)


async def look_at(desk: Desk, session: Session, change_set_id: UUID) -> Proposal:
    everything = await all_proposals(desk, session)
    return await look_closer(desk, session, _pick(everything, change_set_id), everything)


async def look_closer(
    desk: Desk, session: Session, change_set: ChangeSet, everything: Sequence[ChangeSet]
) -> Proposal:
    """``everything`` is what ``all_proposals`` gave."""
    change_set_id = change_set.change_set_id
    of_the_loan = [s for s in everything if s.loan_id == change_set.loan_id]
    of_the_job = [s for s in of_the_loan if _job_and_filing(s) == _job_and_filing(change_set)]
    is_settled = change_set.document_id in rules.settled_filings(of_the_loan)
    may_approve = await desk.may_approve(session)
    waiting = await on_their_way(desk.engine, change_set_id=change_set_id)
    why_not = await _why_not(desk, session, change_set, is_settled, may_approve, waiting)
    newer = [s for s in of_the_job if s.revision > change_set.revision and s.status != "draft"]
    return Proposal(
        change_set=change_set,
        can_decide=why_not is None,
        why_not=why_not,
        can_renew=why_not == RAN_OUT and may_approve,
        on_their_way=[
            OpenDecision(decided_by=w.name, decided_by_id=w.subject, problem=w.problem)
            for w in waiting
        ],
        not_recorded=await _not_recorded(desk, session, change_set),
        earlier_tries=_earlier_tries(change_set, of_the_job),
        newer=max(newer, key=lambda s: s.revision).change_set_id if newer else None,
        first_look=await _first_look(desk, change_set),
    )


async def _first_look(desk: Desk, change_set: ChangeSet) -> FirstLookNote | None:
    async with desk.engine.connect() as conn:
        return (await first_looks_of(conn, change_set.job_id)).get(change_set.document_id)


async def _not_recorded(desk: Desk, session: Session, change_set: ChangeSet) -> str | None:
    """Not once somebody has decided, and not that it had run out if it has been renewed since."""
    if not rules.is_undecided(change_set) and change_set.status != "withdrawn":
        return None
    last = await last_refusal(desk.engine, change_set.change_set_id, session.subject)
    if last is None or (last.code == "expired" and change_set.status == "pending"):
        return None
    return last.problem


def _job_and_filing(change_set: ChangeSet) -> tuple[str, UUID, str]:
    return change_set.proposed_by, change_set.job_id, change_set.document_id


def _earlier_tries(change_set: ChangeSet, of_the_job: Sequence[ChangeSet]) -> Sequence[EarlierTry]:
    rejected = {
        (line.facility_id, line.term_key): (line, earlier.decided_by_name)
        for earlier in sorted(of_the_job, key=lambda s: s.revision)
        if earlier.revision < change_set.revision
        for line in earlier.lines
        if line.status == "rejected"
    }
    tries: list[EarlierTry] = []
    for line in change_set.lines:
        if found := rejected.get((line.facility_id, line.term_key)):
            earlier, by = found
            tries.append(
                EarlierTry(
                    change_id=line.change_id,
                    rejected_value=earlier.new_value,
                    reject_reason=earlier.reject_reason or "",
                    rejected_by=by or "",
                )
            )
    return tries


RAN_OUT = "Nobody decided in time. An approver can renew it, and then it can be decided."


async def _why_not(
    desk: Desk,
    session: Session,
    change_set: ChangeSet,
    is_settled: bool,
    may_approve: bool,
    waiting: Sequence[StoredDecision],
) -> str | None:
    if not rules.is_undecided(change_set):
        return _what_it_is(change_set)
    if is_settled:
        return f"Another job has settled {change_set.document_id}."
    async with desk.engine.begin() as conn:
        try:
            check_job_goes_on(await lock_job_of(conn, change_set))
        except Refused as refused:
            return str(refused)
    if rules.needs_redo(change_set):
        return "Part of it is out of date. The agent is asked to do that part again."
    if change_set.status == "expired":
        return RAN_OUT
    if not may_approve:
        return f"Deciding takes the role approver, which {session.name} doesn't have."
    if change_set.proposed_by == session.subject and not desk.allows_self_approval:
        return f"{session.name} started the job that proposed this, so someone else has to decide."
    if change_set.held_up_by:
        first = change_set.held_up_by[0]
        asked = await waiting_for_answers(desk.engine, loan_id=change_set.loan_id)
        return f"Filings are decided oldest first, and {first} isn't settled yet." + (
            " It waits until an analyst has answered the agent's question about it."
            if any(form.document_id == first for form in asked)
            else ""
        )
    if any(stored.subject == session.subject for stored in waiting):
        return "You have decided. The loan book still has to record it."
    return None


def _what_it_is(change_set: ChangeSet) -> str:
    if change_set.status == "no_changes":
        return (
            "The agent found nothing to change in this filing."
            if change_set.revision == 1
            else "The agent has nothing better to propose for what was rejected or out of date."
        )
    if change_set.status == "draft":
        return "The agent is still working on it."
    if change_set.status == "withdrawn":
        return "It was taken back."
    return "It is decided."


async def decide_for(
    desk: Desk, session: Session, change_set_id: UUID, sent: NewDecision
) -> DecisionResult:
    """Raises Refused, RoleMissing, or NotRecordedYet."""
    approvals = desk.approvals(session)
    await approvals.to_decide.token("loanbook")  # before anything is stored
    change_set = await find_proposal(desk, session, change_set_id)
    decision = Decision(
        change_set_id=change_set_id,
        payload_sha256=sent.payload_sha256,
        lines=tuple(sent.lines),
    )
    stored = await store(desk.engine, session.person, session.session_key, change_set, decision)
    try:
        return await deliver(desk.engine, desk.queue, stored, approvals.decides, faults=desk.faults)
    except NOT_YET as error:
        raise NotRecordedYet(
            f"Your decision is stored, and will be recorded as soon as that is possible. "
            f"{in_words(error)}"
        ) from error


async def renew_for(desk: Desk, session: Session, change_set_id: UUID) -> ChangeSet:
    approvals = desk.approvals(session)
    await approvals.to_decide.token("loanbook")
    change_set = await find_proposal(desk, session, change_set_id)
    async with desk.engine.begin() as conn:
        check_job_goes_on(await lock_job_of(conn, change_set))
    return await approvals.decides.renew_change_set(session.person, change_set_id)


# --- The endpoints ----------------------------------------------------------------------


@router.get("")
async def list_proposals(
    request: Request, session: SignedIn, status: SetStatus | None = None
) -> list[ChangeSet]:
    """What was proposed for every loan that has had a job, oldest filing first."""
    return [
        change_set
        for change_set in await all_proposals(_desk(request), session)
        if status in (None, change_set.status)
    ]


@router.get("/{change_set_id}")
async def read(request: Request, session: SignedIn, change_set_id: UUID) -> Proposal:
    """One proposal, and whether you can decide on it."""
    return await look_at(_desk(request), session, change_set_id)


class Stored(BaseModel):
    detail: str


@router.post("/{change_set_id}/decision", responses={202: {"model": Stored}})
async def decide(
    request: Request,
    response: Response,
    session: SignedIn,
    change_set_id: UUID,
    sent: NewDecision,
) -> DecisionResult | Stored:
    """Approve or reject every line. This writes the approved terms. Safe to send again.

    202 means that the decision is stored and the loan book couldn't be asked yet.
    """
    try:
        return await decide_for(_desk(request), session, change_set_id, sent)
    except NotRecordedYet as waits:
        response.status_code = 202
        return Stored(detail=str(waits))


@router.post("/{change_set_id}/renew")
async def renew(request: Request, session: SignedIn, change_set_id: UUID) -> ChangeSet:
    """Give a proposal that ran out new time for a decision."""
    return await renew_for(_desk(request), session, change_set_id)
