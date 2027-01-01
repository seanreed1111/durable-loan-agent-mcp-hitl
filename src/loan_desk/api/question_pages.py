"""The pages with the agent's questions: the list, and one question with its form.

The page never loads itself again, so nothing that somebody is typing gets lost. If an answer can't
be saved, the page says why and keeps what was filled in.

As on the other pages, text from a filing, from the agent or from a person goes through
``printable`` and ``Markup.format``.
"""

from collections.abc import Sequence
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.responses import Response

from loan_desk.api.desk import Desk
from loan_desk.api.forms import QuestionView, answer_for, look_at_question
from loan_desk.api.page_layout import hidden, notice, page, quoted, who
from loan_desk.api.pages import PROBLEMS, in_words
from loan_desk.api.session import CSRF_FIELD, SESSION_COOKIE, Session, SignedIn
from loan_desk.clock import show_time
from loan_desk.jobs.forms import (
    AnswerIncomplete,
    AnswerRefused,
    NoSuchQuestion,
    list_forms,
    waiting_for_answers,
)
from loan_desk.jobs.questions import LONGEST_NOTE, Answer, Choice, Form, asked
from loan_desk.printable import printable

router = APIRouter(prefix="/questions", include_in_schema=False)

EARLIER_SHOWN = 50
ABOUT_ANSWERS: dict[type[Exception], int] = {
    AnswerIncomplete: 422,
    AnswerRefused: 409,
    NoSuchQuestion: 404,
    **PROBLEMS,
}


def _desk(request: Request) -> Desk:
    return request.app.state.desk


def _token(request: Request) -> str:
    return _desk(request).sessions.csrf_token(request.cookies.get(SESSION_COOKIE, ""))


# --- The list ---------------------------------------------------------------------------


@router.get("")
async def show_all(request: Request, session: SignedIn) -> HTMLResponse:
    engine = _desk(request).engine
    waiting = await waiting_for_answers(engine)
    shown = {form.form_id for form in waiting}
    newest = await list_forms(engine, limit=EARLIER_SHOWN + len(waiting))
    done = [form for form in newest if form.form_id not in shown]
    body = Markup("{}<h2>Waiting for an answer</h2>\n{}{}").format(
        who(session, _token(request)),
        _list(waiting, is_waiting=True) or Markup("<p>The agent isn't asking anything now.</p>\n"),
        Markup("<h2>Earlier</h2>\n{}").format(_list(done)) if done else "",
    )
    return page(body)


def _list(forms: Sequence[Form], *, is_waiting: bool = False) -> Markup:
    return Markup("").join(
        Markup(
            '<div class="job"><p><a href="/questions/{}"><strong>{}</strong></a>, {}</p>\n'
            '<p>{}</p>\n<p class="quiet">{}</p></div>\n'
        ).format(
            form.form_id,
            printable(form.document_id),
            printable(form.loan_id),
            asked(form),
            _standing(form, is_waiting=is_waiting),
        )
        for form in forms
    )


def _standing(form: Form, *, is_waiting: bool) -> str:
    if form.state == "answered":
        assert form.answered_at is not None
        return f"Answered by {printable(form.answered_by_name)}, {show_time(form.answered_at)}"
    if form.state == "closed":
        return f"Not answered. {printable(form.closed_because)}"
    asked_at = f"Asked {show_time(form.asked_at)}"
    return asked_at if is_waiting else f"{asked_at}. The job that asks this has failed"


# --- One question -----------------------------------------------------------------------


@router.get("/{form_id}")
async def show_one(request: Request, session: SignedIn, form_id: UUID) -> HTMLResponse:
    return await _show(request, session, form_id)


@router.post("/{form_id}/answer")
async def answer(request: Request, session: SignedIn, form_id: UUID) -> Response:
    form = await request.form()
    try:
        try:
            # Browsers send a new line in a text as two characters, and count it as one.
            note = _typed(form, "note").replace("\r\n", "\n")
            sent = Answer(choice=_typed(form, "choice"), note=note)
        except ValidationError as error:
            raise AnswerIncomplete(
                f"The note can have {LONGEST_NOTE} characters at most, and no control characters."
            ) from error
        await answer_for(_desk(request), session, form_id, sent)
    except tuple(ABOUT_ANSWERS) as problem:
        return await _show(request, session, form_id, problem=problem, form=form)
    return RedirectResponse(f"/questions/{form_id}", status_code=303)


def _typed(form: FormData | None, name: str) -> str:
    value = form.get(name) if form else None
    return value if isinstance(value, str) else ""


async def _show(
    request: Request,
    session: Session,
    form_id: UUID,
    *,
    problem: Exception | None = None,
    form: FormData | None = None,
) -> HTMLResponse:
    """``form`` is what was typed already, for when it couldn't be saved."""
    token = _token(request)
    above = who(session, token)
    status = 200 if problem is None else _status_for(problem)
    if problem is not None:
        above += notice(f"Your answer isn't saved. {in_words(problem)}")
    try:
        question = await look_at_question(_desk(request), session, form_id)
    except NoSuchQuestion as missing:
        return page(above if problem else above + notice(missing), status=404)
    if question.can_answer:
        below = _form(question, token, form)
    else:
        below = _answered(question) if question.answer else Markup("")
        if question.why_not and not question.answer and problem is None:
            below += notice(question.why_not)
        if typed := _typed(form, "note"):  # so that nobody has to write it a second time
            below += Markup("<p>You had written:</p>\n<p>{}</p>\n").format(quoted(typed))
    body = Markup("{}<h2>{}, {}</h2>\n{}{}").format(
        above,
        printable(question.document_id),
        printable(question.loan_id),
        _about(question),
        below,
    )
    return page(body, status=status)


def _status_for(problem: Exception) -> int:
    return next(code for kind, code in ABOUT_ANSWERS.items() if isinstance(problem, kind))


def _about(question: QuestionView) -> Markup:
    facts: list[tuple[str, str]] = []
    for number, passage in enumerate(question.passages, start=1):
        name = f"Passage {number}" if len(question.passages) > 1 else "The passage"
        facts.append(
            (
                name,
                f"{quoted(passage.quote)} Section {passage.section_id} of {passage.document_id}",
            )
        )
    for number, facility in enumerate(question.facilities, start=1):
        proposed = ", which the agent has proposed to add" if facility.is_proposed else ""
        facts.append(
            (
                f"Facility {number}",
                f"{quoted(facility.name)}, with the id {facility.facility_id}{proposed}",
            )
        )
    facts.append(("The agent says", quoted(question.agent_says)))
    return Markup("<p><strong>{}</strong></p>\n<dl>{}</dl>\n").format(
        question.question,
        Markup("").join(
            Markup("<dt>{}</dt><dd>{}</dd>\n").format(name, printable(words))
            for name, words in facts
        ),
    )


def _form(question: QuestionView, token: str, form: FormData | None) -> Markup:
    return Markup(
        '<form method="post" action="/questions/{}/answer">{}\n'
        '<fieldset class="change"><legend>Your answer</legend>\n{}'
        '<label>Note for the agent <textarea name="note" rows="3" maxlength="{}">{}</textarea>'
        "</label>\n</fieldset>\n"
        '<p class="quiet">Nothing is written to the loan by this. The agent goes by your answer '
        "when it proposes, and so do later jobs for this loan. An approver still decides. You "
        "can't change an answer.{}</p>\n"
        '<p><button class="first">Send my answer</button></p></form>\n'
    ).format(
        question.form_id,
        hidden(CSRF_FIELD, token),
        Markup("").join(_choice(choice, _typed(form, "choice")) for choice in question.choices),
        LONGEST_NOTE,
        _typed(form, "note"),
        " If you have the document, add it to the loan's filings before you answer: the agent goes "
        "on at once, and it can't read a document from a note."
        if question.kind == "missing_document"
        else "",
    )


def _choice(choice: Choice, chosen: str) -> Markup:
    return Markup(
        '<label><input type="radio" name="choice" value="{}" required{}> {}</label>\n'
    ).format(choice.value, Markup(" checked") if choice.value == chosen else "", choice.label)


def _answered(question: QuestionView) -> Markup:
    assert question.answer is not None and question.answered_at is not None
    given = next(c.label for c in question.choices if c.value == question.answer.choice)
    note = question.answer.note
    return Markup(
        '<p><strong>{}.</strong>{}</p>\n<p class="quiet">Answered by {}, {}.</p>\n'
    ).format(
        given,
        f" Note: {quoted(note)}" if note else "",
        printable(question.answered_by),
        show_time(question.answered_at),
    )
