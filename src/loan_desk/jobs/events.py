"""What happened in a job, as a numbered list that a client can poll without missing anything.

An event is only added while its job's row is locked. So the numbers have no gaps, and a client that
has seen number 7 will never find a new number 6.
"""

import datetime as dt
import json
from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

EventKind = Literal[
    "queued",
    "running",
    "waiting_for_person",
    "succeeded",
    "failed",
    "cancelled",
    "filing_started",
    "filing_submitted",
    "filing_reopened",
    "filing_decided",
    "proposals_withdrawn",
    "proposals_still_open",
    "conversation_lost",
    "first_look_done",
    "first_look_failed",
    "question_asked",
    "question_answered",
    "question_closed",
]


class JobEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_no: int
    at: dt.datetime
    kind: EventKind
    details: dict[str, Any]


async def add_event(conn: AsyncConnection, job_id: UUID, kind: EventKind, **details: Any) -> None:
    """Only for a caller that has locked the job's row in this transaction."""
    await conn.execute(
        text(
            """
            INSERT INTO desk.job_events (job_id, event_no, kind, details)
            SELECT :job_id, coalesce(max(event_no), 0) + 1, :kind, CAST(:details AS jsonb)
            FROM desk.job_events WHERE job_id = :job_id
            """
        ),
        {"job_id": job_id, "kind": kind, "details": json.dumps(details)},
    )


async def events_after(conn: AsyncConnection, job_id: UUID, after: int = 0) -> Sequence[JobEvent]:
    rows = await conn.execute(
        text(
            """
            SELECT event_no, at, kind, details FROM desk.job_events
            WHERE job_id = :job_id AND event_no > :after ORDER BY event_no
            """
        ),
        {"job_id": job_id, "after": after},
    )
    return [JobEvent.model_validate(dict(row)) for row in rows.mappings()]
