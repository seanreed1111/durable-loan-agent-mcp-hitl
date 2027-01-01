"""The agent's questions in the database, and what an answer sets off.

A question is asked in one transaction with the step that waits for it. An answer is saved in one
transaction with everything that follows from it: the filing is to be done again, and the job goes
back in the queue. So there is no moment in between at which a program that dies could leave an
answer that nobody acts on.

The worker may be at work on the job's other filings when the answer comes, and about to leave the
job as waiting. Both sides lock the job's row first, as for decisions: whoever comes second sees
what the other one did.

Answers outlive their job. The next one for the same loan gets them too, and a question that a
person has answered already isn't put to them again.
"""

import datetime as dt
import json
from collections.abc import Sequence
from uuid import UUID

import structlog
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.jobs.events import add_event
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.questions import (
    MOST_QUESTIONS,
    Answer,
    FacilityChoice,
    Form,
    FormState,
    Question,
    problem_with,
)
from loan_desk.jobs.states import ACTIVE, Job, change_state, lock_job, storable
from loan_desk.loanbook.models import Actor
from loan_desk.loanbook.service import sha256_of
from loan_desk.ports import CannotAsk, JobQueue

logger = structlog.get_logger()


class NoSuchQuestion(Exception):
    """There is no question with this id."""


class AnswerRefused(Exception):
    """Nobody can answer this question any more, or not now."""


class AnswerIncomplete(Exception):
    """This isn't one of the answers, or something is missing in it."""


# --- The worker's side ------------------------------------------------------------------


async def ask(
    conn: AsyncConnection,
    job: Job,
    document_id: str,
    question: Question,
    facilities: Sequence[FacilityChoice],
) -> Form:
    """Put a question to a person, or give the one that is there already. ``job`` is locked."""
    sha256 = _sha256_of(document_id, question, facilities)
    rows = await conn.execute(
        text(
            """
            SELECT *, question_sha256 = :sha256 AS is_the_same FROM desk.forms
            WHERE loan_id = :loan_id AND document_id = :document_id
              AND (job_id = :job_id OR (state = 'answered' AND question_sha256 = :sha256))
            ORDER BY answered_at DESC NULLS LAST
            """
        ),
        {
            "loan_id": job.loan_id,
            "document_id": document_id,
            "job_id": job.job_id,
            "sha256": sha256,
        },
    )
    earlier = rows.mappings().all()
    for row in earlier:
        if row["is_the_same"] and row["state"] != "closed":
            return _form(row)
    own = [row for row in earlier if row["job_id"] == job.job_id]
    if any(row["state"] == "open" for row in own):
        raise CannotAsk(
            f"{document_id} waits for the answer to another question already. Stop working on it "
            "now. You can ask the next one once you have that answer."
        )
    if len(own) >= MOST_QUESTIONS:
        raise CannotAsk(
            f"You have asked {len(own)} questions about {document_id}, and that is the most. Go by "
            "the answers that you have."
        )
    details = question.model_dump(mode="json", include={"passages", "why"})
    details["why"] = storable(question.why)
    details["facilities"] = [facility.model_dump(mode="json") for facility in facilities]
    rows = await conn.execute(
        text(
            """
            INSERT INTO desk.forms
              (form_id, job_id, loan_id, document_id, kind, details, question_sha256)
            VALUES (uuidv7(), :job_id, :loan_id, :document_id, :kind, CAST(:details AS jsonb),
                    :sha256)
            RETURNING *
            """
        ),
        {
            "job_id": job.job_id,
            "loan_id": job.loan_id,
            "document_id": document_id,
            "kind": question.kind,
            "details": json.dumps(details),
            "sha256": sha256,
        },
    )
    form = _form(rows.mappings().one())
    await conn.execute(
        text(
            """
            UPDATE desk.job_steps SET state = 'pending', problem = NULL
            WHERE job_id = :job_id AND document_id = :document_id
            """
        ),
        {"job_id": job.job_id, "document_id": document_id},
    )
    await add_event(
        conn,
        job.job_id,
        "question_asked",
        document_id=document_id,
        form_id=str(form.form_id),
        question=form.kind,
    )
    return form


def _sha256_of(document_id: str, question: Question, facilities: Sequence[FacilityChoice]) -> str:
    """What makes two questions the same. Not the agent's reason, which it words anew each time,
    and not the order of the passages. The facilities are in it, because an answer was given with
    these to choose from."""
    return sha256_of(
        [
            document_id,
            question.kind,
            sorted(
                [passage.document_id, passage.section_id, " ".join(passage.quote.split())]
                for passage in question.passages
            ),
            [facility.facility_id for facility in facilities],
        ]
    )


async def known_to(conn: AsyncConnection, job: Job) -> Sequence[Form]:
    """What a job can go by: its own open questions, and everything that people have answered about
    its loan, in any job, the newest answer last. Two jobs can have asked the same, and then only
    the newer answer counts."""
    rows = await conn.execute(
        text(
            """
            SELECT * FROM (
              SELECT DISTINCT ON (state, question_sha256) * FROM desk.forms
              WHERE loan_id = :loan_id
                AND (state = 'answered' OR (state = 'open' AND job_id = :job_id))
              ORDER BY state, question_sha256, answered_at DESC
            ) newest
            ORDER BY answered_at NULLS LAST, form_id
            """
        ),
        {"loan_id": job.loan_id, "job_id": job.job_id},
    )
    return [_form(row) for row in rows.mappings()]


async def close_answered_elsewhere(conn: AsyncConnection, job: Job) -> None:
    """While this job had failed, another one may have asked the same and got an answer. Nobody has
    to answer it a second time. Only for a caller that has locked the job's row."""
    found = await conn.scalars(
        text(
            """
            SELECT document_id FROM desk.forms f
            WHERE job_id = :job_id AND state = 'open' AND EXISTS (
              SELECT FROM desk.forms other
              WHERE other.loan_id = f.loan_id AND other.question_sha256 = f.question_sha256
                AND other.state = 'answered')
            """
        ),
        {"job_id": job.job_id},
    )
    for document_id in found.all():
        because = "Another job asked the same, and got an answer."
        await close_open(conn, job.job_id, because, document_id=document_id)


async def close_open(
    conn: AsyncConnection, job_id: UUID, because: str, *, document_id: str | None = None
) -> None:
    """Nobody has to answer these any more. Only for a caller that has locked the job's row."""
    closed = await conn.execute(
        text(
            """
            UPDATE desk.forms SET state = 'closed', closed_because = :because
            WHERE job_id = :job_id AND state = 'open'
              AND (CAST(:document_id AS text) IS NULL OR document_id = :document_id)
            RETURNING form_id, document_id
            """
        ),
        {"job_id": job_id, "because": because, "document_id": document_id},
    )
    for row in closed.all():
        await add_event(
            conn,
            job_id,
            "question_closed",
            document_id=row.document_id,
            form_id=str(row.form_id),
            reason=because,
        )


async def has_answer_since(conn: AsyncConnection, job_id: UUID, moment: dt.datetime) -> bool:
    """Only for a caller that has locked the job's row."""
    return bool(
        await conn.scalar(
            text(
                "SELECT EXISTS (SELECT FROM desk.forms "
                "WHERE job_id = :job_id AND answered_at > :moment)"
            ),
            {"job_id": job_id, "moment": moment},
        )
    )


# --- The person's side ------------------------------------------------------------------


async def answer_form(
    engine: AsyncEngine,
    queue: JobQueue,
    person: Actor,
    form_id: UUID,
    answer: Answer,
    *,
    faults: Faults | None = None,
) -> Form:
    """Save what this person has answered, and have the job go on. The same answer sent twice is
    one answer. Raises NoSuchQuestion, AnswerRefused or AnswerIncomplete."""
    job_id = (await find_form(engine, form_id)).job_id
    if answer.note:
        answer = answer.model_copy(update={"note": storable(answer.note)})
    async with engine.begin() as conn:
        job = await lock_job(conn, job_id)
        rows = await conn.execute(
            text("SELECT * FROM desk.forms WHERE form_id = :form_id FOR UPDATE"),
            {"form_id": form_id},
        )
        form = _form(rows.mappings().one())
        if (form.state, form.answered_by, form.answer) == ("answered", person.subject, answer):
            return form
        if why := why_not_now(form, job):
            raise AnswerRefused(why)
        if problem := problem_with(form, answer):
            raise AnswerIncomplete(problem)
        rows = await conn.execute(
            text(
                """
                UPDATE desk.forms
                SET state = 'answered', answer = CAST(:answer AS jsonb), answered_by = :subject,
                    answered_by_name = :name, answered_at = clock_timestamp()
                WHERE form_id = :form_id RETURNING *
                """
            ),
            {
                "form_id": form_id,
                "answer": answer.model_dump_json(),
                "subject": person.subject,
                "name": person.name,
            },
        )
        form = _form(rows.mappings().one())
        # The filing gets all of its tries back, and so do others, which may have needed this.
        await conn.execute(
            text(
                """
                UPDATE desk.job_steps SET attempts = 0, problem = NULL
                WHERE job_id = :job_id AND state = 'pending'
                """
            ),
            {"job_id": job_id},
        )
        await add_event(
            conn,
            job_id,
            "question_answered",
            document_id=form.document_id,
            form_id=str(form_id),
            answered_by=person.name,
        )
        if job.state == "waiting_for_person" and "question" in job.waiting_for:
            await change_state(conn, job_id, "queued", reason="a person has answered")
            await queue.put_run(conn, job_id)
    logger.info("question_answered", job_id=str(job_id), subject=person.subject)
    if faults:
        await faults.hold("after_answer", form.document_id, job_id=job_id)
    return form


def why_not_now(form: Form, job: Job) -> str | None:
    """Why nobody can answer this question, whoever it is."""
    if form.state == "answered":
        return f"{form.answered_by_name} has answered this already."
    if form.state == "closed":
        return f"Nobody has to answer this any more. {form.closed_because}"
    if job.state == "failed":
        return f"The job that asks this has failed. {job.started_by_name} has to resume it first."
    if job.state not in ACTIVE:
        return "The job that asked this has ended."
    return None


async def find_form(engine: AsyncEngine, form_id: UUID) -> Form:
    for form in await list_forms(engine, form_id=form_id):
        return form
    raise NoSuchQuestion("There is no such question.")


async def list_forms(
    engine: AsyncEngine,
    *,
    form_id: UUID | None = None,
    state: FormState | None = None,
    limit: int = 100,
) -> Sequence[Form]:
    """The newest first."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT * FROM desk.forms
                WHERE (CAST(:form_id AS uuid) IS NULL OR form_id = :form_id)
                  AND (CAST(:state AS text) IS NULL OR state = :state)
                ORDER BY asked_at DESC, form_id DESC LIMIT :limit
                """
            ),
            {"form_id": form_id, "state": state, "limit": limit},
        )
        return [_form(row) for row in rows.mappings()]


async def open_questions(conn: AsyncConnection, job_id: UUID) -> Sequence[Form]:
    rows = await conn.execute(
        text(
            "SELECT * FROM desk.forms WHERE job_id = :job_id AND state = 'open' ORDER BY asked_at"
        ),
        {"job_id": job_id},
    )
    return [_form(row) for row in rows.mappings()]


async def waiting_for_answers(
    engine: AsyncEngine, *, loan_id: str | None = None, limit: int = 100
) -> Sequence[Form]:
    """The questions that somebody can answer now, the oldest first. Not those of a failed job,
    which has to be resumed first."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT f.* FROM desk.forms f JOIN desk.jobs j USING (job_id)
                WHERE f.state = 'open' AND j.state = ANY(:active)
                  AND (CAST(:loan_id AS text) IS NULL OR f.loan_id = :loan_id)
                ORDER BY f.asked_at, f.form_id LIMIT :limit
                """
            ),
            {"active": sorted(ACTIVE), "loan_id": loan_id, "limit": limit},
        )
        return [_form(row) for row in rows.mappings()]


def _form(row: RowMapping) -> Form:
    return Form.model_validate({**row, **row["details"]})
