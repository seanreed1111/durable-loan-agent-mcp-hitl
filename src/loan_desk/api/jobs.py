"""The job endpoints. They only change the job and the queue. The work is done by the worker.

Until sign-in exists, in phase 7, every request counts as coming from ``DESK_DEV_USER``.
"""

import datetime as dt
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.api.desk import Desk
from loan_desk.jobs.control import cancel_job, resume_job, start_job
from loan_desk.jobs.events import JobEvent, events_after
from loan_desk.jobs.states import Job, JobState, NoSuchJob, WaitingFor, find_job
from loan_desk.loanbook.models import Id

router = APIRouter(prefix="/jobs", tags=["jobs"])


class NewJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    loan_id: Id = Field(examples=["tiny-loan"])


class FilingProgress(BaseModel):
    document_id: str
    state: Literal["started", "submitted"]
    changes: int | None = Field(description="How many changes the agent proposed.")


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
    created_at: dt.datetime
    updated_at: dt.datetime
    attempts: int = Field(description="Runs that came to an end. A run cut short isn't one.")
    filings: list[FilingProgress] = Field(description="The filings of the latest run, in order.")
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


@router.post("", status_code=202)
async def start(
    request: Request, response: Response, new: NewJob, idempotency_key: IdempotencyKey
) -> JobView:
    """Start a job for a loan. Poll the address in `Location` to follow it."""
    desk = _desk(request)
    if not await desk.filings.list_filings(new.loan_id):
        raise NoSuchLoan(f"There are no filings for {new.loan_id}. `desk loan seed` adds a loan.")
    job = await start_job(desk.engine, desk.queue, desk.person, new.loan_id, idempotency_key)
    response.headers["Location"] = f"/jobs/{job.job_id}"
    return await _view(desk, job.job_id)


@router.get("")
async def list_jobs(
    request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[JobView]:
    """The newest jobs first."""
    desk = _desk(request)
    async with _reading(desk) as conn:
        ids = await conn.scalars(
            text("SELECT job_id FROM desk.jobs ORDER BY job_id DESC LIMIT :limit"), {"limit": limit}
        )
        return [await _view_on(conn, desk, job_id) for job_id in ids.all()]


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
async def resume(request: Request, job_id: UUID) -> JobView:
    """Run a job again that failed or waits."""
    desk = _desk(request)
    await resume_job(desk.engine, desk.queue, desk.person, job_id, desk.limits)
    return await _view(desk, job_id)


@router.post("/{job_id}/cancel", status_code=202)
async def cancel(request: Request, job_id: UUID) -> JobView:
    """Stop a job for good. The worker takes back its undecided proposals a moment later."""
    desk = _desk(request)
    await cancel_job(desk.engine, desk.queue, desk.person, job_id)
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
    return JobView(
        **job.model_dump(include=_SHOWN),
        started_by=job.started_by_name,
        filings=progress(events),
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


def progress(events: Sequence[JobEvent]) -> list[FilingProgress]:
    """The filings that the latest run which got to any has worked on."""
    filings: dict[str, FilingProgress] = {}
    is_new_run = False
    for event in events:
        if event.kind == "running":
            is_new_run = True
        elif event.kind in ("filing_started", "filing_submitted"):
            if is_new_run:
                filings, is_new_run = {}, False
            document_id = event.details["document_id"]
            filings[document_id] = FilingProgress(
                document_id=document_id,
                state="started" if event.kind == "filing_started" else "submitted",
                changes=event.details.get("changes"),
            )
    return list(filings.values())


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
