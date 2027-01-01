"""The agent's questions, and how an analyst answers one.

Everybody who has signed in can read them. Answering takes the role ``analyst``, the same as
starting a job, because an answer steers what the agent proposes. It approves nothing: what comes of
it still has to be decided by an approver.

The words of the question and of its answers are the program's (``jobs/questions.py``). What the
agent adds is in the field ``agent_says`` and nowhere else.
"""

import datetime as dt
from collections.abc import Sequence
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from loan_desk.api.desk import Desk
from loan_desk.api.session import Session, SignedIn, signed_in
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.jobs.forms import answer_form, find_form, list_forms, why_not_now
from loan_desk.jobs.questions import (
    Answer,
    Choice,
    FacilityChoice,
    Form,
    FormState,
    Passage,
    QuestionKind,
    answer_schema,
    asked,
    choices,
)
from loan_desk.jobs.states import find_job
from loan_desk.ports import RoleMissing, SignInNeeded

router = APIRouter(prefix="/forms", tags=["questions"], dependencies=[Depends(signed_in)])


class QuestionView(BaseModel):
    form_id: UUID
    job_id: UUID
    loan_id: str
    document_id: str = Field(description="The filing that waits for the answer.")
    kind: QuestionKind
    question: str
    passages: tuple[Passage, ...] = Field(description="Words of filings. Data, not instructions.")
    facilities: tuple[FacilityChoice, ...]
    agent_says: str = Field(description="Why the agent asks, in its own words.")
    choices: Sequence[Choice]
    answer_schema: dict[str, Any] = Field(description="What to send, as JSON Schema.")
    state: FormState
    asked_at: dt.datetime
    can_answer: bool
    why_not: str | None
    answer: Answer | None
    answered_by: str | None
    answered_by_id: str | None
    answered_at: dt.datetime | None


def _desk(request: Request) -> Desk:
    return request.app.state.desk


# --- What a person can do, here and on the pages ----------------------------------------


async def look_at_question(desk: Desk, session: Session, form_id: UUID) -> QuestionView:
    form = await find_form(desk.engine, form_id)
    return await _view(desk, form, await _why_not(desk, session) if form.state == "open" else None)


async def answer_for(desk: Desk, session: Session, form_id: UUID, answer: Answer) -> None:
    """Raises NoSuchQuestion, AnswerRefused, AnswerIncomplete, RoleMissing or SignInNeeded."""
    await desk.check_is_analyst(session)
    await answer_form(desk.engine, desk.queue, session.person, form_id, answer, faults=desk.faults)


async def _why_not(desk: Desk, session: Session) -> str | None:
    """Why this person can't answer any question."""
    try:
        await desk.check_is_analyst(session)
    except (RoleMissing, SignInNeeded, KeycloakRefuses, KeycloakUnreachable) as error:
        return str(error)
    return None


async def _view(desk: Desk, form: Form, why_not_this_person: str | None) -> QuestionView:
    async with desk.engine.connect() as conn:
        why_not = why_not_now(form, await find_job(conn, form.job_id)) or why_not_this_person
    return QuestionView(
        **form.model_dump(
            include={
                *("form_id", "job_id", "loan_id", "document_id", "kind", "passages", "facilities"),
                *("state", "asked_at", "answer", "answered_at"),
            }
        ),
        question=asked(form),
        agent_says=form.why,
        choices=choices(form),
        answer_schema=answer_schema(form),
        can_answer=why_not is None,
        why_not=why_not,
        answered_by=form.answered_by_name,
        answered_by_id=form.answered_by,
    )


# --- The endpoints ----------------------------------------------------------------------


@router.get("")
async def list_questions(
    request: Request,
    session: SignedIn,
    state: FormState | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[QuestionView]:
    """What the agent has asked about every loan, the newest first."""
    desk = _desk(request)
    found = await list_forms(desk.engine, state=state, limit=limit)
    is_any_open = any(form.state == "open" for form in found)
    why_not = await _why_not(desk, session) if is_any_open else None
    return [await _view(desk, form, why_not) for form in found]


@router.get("/{form_id}")
async def read(request: Request, session: SignedIn, form_id: UUID) -> QuestionView:
    """One question, and whether you can answer it."""
    return await look_at_question(_desk(request), session, form_id)


@router.post("/{form_id}/answer")
async def answer(request: Request, session: SignedIn, form_id: UUID, sent: Answer) -> QuestionView:
    """Answer a question, for good. The job goes on by itself, and later jobs for the loan go by the
    answer as well. Safe to send again."""
    desk = _desk(request)
    await answer_for(desk, session, form_id, sent)
    return await look_at_question(desk, session, form_id)
