"""The job endpoints. They only change the job and the queue. The work is done by the worker.

Everybody who has signed in can follow every job. An analyst can start one, and only the person who
started a job can resume or cancel it.
"""

import datetime as dt
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.api.desk import Desk
from loan_desk.api.session import Session, SignedIn, signed_in
from loan_desk.jobs.control import cancel_job, check_is_theirs, resume_job, start_job
from loan_desk.jobs.events import JobEvent, events_after
from loan_desk.jobs.forms import open_questions
from loan_desk.jobs.model_routes import FirstLookNote, first_looks_of
from loan_desk.jobs.states import Job, JobState, NoSuchJob, WaitingFor, find_job
from loan_desk.jobs.steps import load_steps
from loan_desk.loanbook.models import Id, NotWritten
from loan_desk.ports import Step

router = APIRouter(prefix="/jobs", tags=["jobs"], dependencies=[Depends(signed_in)])


class NewJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    loan_id: Id = Field(examples=["tiny-loan"])


class FilingProgress(BaseModel):
    document_id: str
    state: Literal["not_started", "started", "waits_for_answer", "submitted", "again"] = Field(
        description="`again` means that it was submitted once, and part of it has to be proposed "
        "again: a person rejected it, or what it builds on has changed. `waits_for_answer` means "
        "that the agent has asked a person about it: see `open_questions`."
    )
    changes: int | None = Field(description="How many changes the agent proposed.")
    attempts: int = Field(description="Tries so far. A worker that was killed used one up.")
    problem: str | None = Field(description="Why the last try didn't finish it.")
    first_look: FirstLookNote | None = Field(
        default=None,
        description="If a cheaper model went through this filing first: its name, the sections "
        "that the agent was told to read, and those that were left out or are gone.",
    )


class OpenQuestion(BaseModel):
    form_id: UUID = Field(description="Answer it at /forms/{form_id}/answer.")
    document_id: str


class Spend(BaseModel):
    """What the model used so far."""

    replies: int
    input_tokens: int = Field(description="Includes what came from the prompt cache.")
    output_tokens: int
    usd_at_api_prices: Decimal = Field(
        description="What it would cost with a real Claude model. The scripted model is free."
    )
    usd_counted: Decimal = Field(description="The part that counts towards the spending limits.")


class JobView(BaseModel):
    job_id: UUID
    loan_id: str
    state: JobState
    waiting_for: tuple[WaitingFor, ...]
    problem: str | None = Field(description="Why it failed, or which limit it waits at.")
    started_by: str
    started_by_id: str = Field(description="The person's id at Keycloak and in the loan book.")
    created_at: dt.datetime
    updated_at: dt.datetime
    attempts: int = Field(description="Runs that came to an end. A run cut short isn't one.")
    filings: list[FilingProgress] = Field(
        description="The filings that weren't settled before this job, in order. Empty until a "
        "worker has looked at the loan."
    )
    not_written: list[NotWritten] = Field(
        description="What the filings change and isn't a loan term, once the job has succeeded."
    )
    open_questions: list[OpenQuestion] = Field(description="What the agent has asked.")
    last_event_no: int
    spend: Spend


class Events(BaseModel):
    events: Sequence[JobEvent]
    last_event_no: int = Field(description="Send this as `after` next time.")


IdempotencyKey = Annotated[
    str,
    Header(
        min_length=1,
        max_length=255,
        description="Any text, new for each job. Sending the same request again with the same key "
        "gives the same job, so it is safe to repeat after a timeout.",
    ),
]


def _desk(request: Request) -> Desk:
    return request.app.state.desk


# --- What a person can do, here and on the page -----------------------------------------


async def start_for(desk: Desk, session: Session, loan_id: str, idempotency_key: str) -> Job:
    await desk.check_agent_can_work(session)
    if not await desk.filings(session.person).list_filings(loan_id):
        raise NoSuchLoan(f"There are no filings for {loan_id}. `desk loan seed` adds a loan.")
    return await start_job(desk.engine, desk.queue, session.person, loan_id, idempotency_key)


async def resume_for(desk: Desk, session: Session, job_id: UUID) -> None:
    async with desk.engine.connect() as conn:
        check_is_theirs(await find_job(conn, job_id), session.person)
    await desk.check_agent_can_work(session)
    await resume_job(desk.engine, desk.queue, session.person, job_id, desk.limits)


async def cancel_for(desk: Desk, session: Session, job_id: UUID) -> None:
    await cancel_job(desk.engine, desk.queue, session.person, job_id)


async def newest_jobs(desk: Desk, limit: int) -> list["JobView"]:
    async with _reading(desk) as conn:
        ids = await conn.scalars(
            text("SELECT job_id FROM desk.jobs ORDER BY job_id DESC LIMIT :limit"), {"limit": limit}
        )
        return [await _view_on(conn, desk, job_id) for job_id in ids.all()]


# --- The endpoints ----------------------------------------------------------------------


@router.post("", status_code=202)
async def start(
    request: Request,
    response: Response,
    session: SignedIn,
    new: NewJob,
    idempotency_key: IdempotencyKey,
) -> JobView:
    """Start a job for a loan. Poll the address in `Location` to follow it."""
    desk = _desk(request)
    job = await start_for(desk, session, new.loan_id, idempotency_key)
    response.headers["Location"] = f"/jobs/{job.job_id}"
    return await _view(desk, job.job_id)


@router.get("")
async def list_jobs(
    request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[JobView]:
    """The newest jobs first."""
    return await newest_jobs(_desk(request), limit)


@router.get("/{job_id}")
async def read(request: Request, job_id: UUID) -> JobView:
    """Where a job stands."""
    return await _view(_desk(request), job_id)


@router.get("/{job_id}/events")
async def read_events(
    request: Request, job_id: UUID, after: Annotated[int, Query(ge=0)] = 0
) -> Events:
    """What happened in a job since the event with this number."""
    async with _desk(request).engine.connect() as conn:
        await find_job(conn, job_id)
        events = await events_after(conn, job_id, after)
    return Events(events=events, last_event_no=events[-1].event_no if events else after)


@router.post("/{job_id}/resume", status_code=202)
async def resume(request: Request, session: SignedIn, job_id: UUID) -> JobView:
    """Run a job again that failed or waits."""
    desk = _desk(request)
    await resume_for(desk, session, job_id)
    return await _view(desk, job_id)


@router.post("/{job_id}/cancel", status_code=202)
async def cancel(request: Request, session: SignedIn, job_id: UUID) -> JobView:
    """Stop a job for good. The worker takes back its undecided proposals a moment later."""
    desk = _desk(request)
    await cancel_for(desk, session, job_id)
    return await _view(desk, job_id)


class NoSuchLoan(NoSuchJob):
    """The loan isn't in the database, or has no filings."""


async def _view(desk: Desk, job_id: UUID) -> JobView:
    async with _reading(desk) as conn:
        return await _view_on(conn, desk, job_id)


@asynccontextmanager
async def _reading(desk: Desk) -> AsyncGenerator[AsyncConnection]:
    """Everything read here is from one moment. Otherwise a view could show an old state together
    with the number of the event that changed it, and a client would never hear of the change."""
    async with desk.engine.connect() as conn:
        yield await conn.execution_options(isolation_level="REPEATABLE READ")


async def _view_on(conn: AsyncConnection, desk: Desk, job_id: UUID) -> JobView:
    job = await find_job(conn, job_id)
    events = await events_after(conn, job_id)
    was_done = {
        event.details["document_id"]: event.kind == "filing_reopened"
        for event in events
        if event.kind in ("filing_submitted", "filing_reopened")
    }
    again = {document_id for document_id, is_open in was_done.items() if is_open}
    looks = await first_looks_of(conn, job_id)
    return JobView(
        **job.model_dump(include=_SHOWN),
        started_by=job.started_by_name,
        started_by_id=job.started_by,
        filings=[
            progress(step, is_again=step.document_id in again).model_copy(
                update={"first_look": looks.get(step.document_id)}
            )
            for step in await load_steps(conn, job_id)
        ],
        not_written=events[-1].details.get("not_written", ()),
        open_questions=[
            OpenQuestion(form_id=form.form_id, document_id=form.document_id)
            for form in await open_questions(conn, job_id)
        ],
        last_event_no=events[-1].event_no,
        spend=await _spend(conn, desk, job),
    )


_SHOWN = {
    "job_id",
    "loan_id",
    "state",
    "waiting_for",
    "problem",
    "created_at",
    "updated_at",
    "attempts",
}


def progress(step: Step, *, is_again: bool = False) -> FilingProgress:
    if step.state == "blocked":
        state = "waits_for_answer"
    elif step.state == "done":
        state = "submitted"
    else:
        state = "again" if is_again else "started" if step.attempts else "not_started"
    return FilingProgress(state=state, **step.model_dump(exclude={"state"}))


async def _spend(conn: AsyncConnection, desk: Desk, job: Job) -> Spend:
    rows = await conn.execute(
        text(
            """
            SELECT count(message_id) AS replies,
                   coalesce(sum(input_tokens + cache_write_tokens + cache_read_tokens), 0)
                     AS input_tokens,
                   coalesce(sum(output_tokens), 0) AS output_tokens,
                   coalesce(sum(usd), 0) AS usd_at_api_prices,
                   coalesce(sum(usd) FILTER (WHERE model_source = ANY(:counted)), 0) AS usd_counted
            FROM desk.model_usage WHERE job_id = :job_id
            """
        ),
        {"job_id": job.job_id, "counted": list(desk.limits.counted_sources)},
    )
    return Spend.model_validate(dict(rows.mappings().one()))
