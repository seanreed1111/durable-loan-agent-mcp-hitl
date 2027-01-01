"""The pages with what the agent has proposed: the list, and one proposal with its form.

A person sees every line with the words of the filing behind it, and answers each one. No answer is
chosen beforehand. What was typed stays in the form when something is missing. The form carries the
fingerprint of the proposal as it was shown, so nobody can approve something that they didn't see.

Text from a filing or from the agent goes through ``printable`` and through ``Markup.format``. The
first takes out invisible characters, and the second makes sure that the rest is only text.
"""

import datetime as dt
from collections.abc import Callable, Collection, Sequence
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup
from sqlalchemy import text
from starlette.datastructures import FormData
from starlette.responses import Response

from loan_desk.api.change_sets import (
    EarlierTry,
    NewDecision,
    NotRecordedYet,
    Proposal,
    all_proposals,
    decide_for,
    look_at,
    look_closer,
    renew_for,
    status_of,
)
from loan_desk.api.desk import Desk
from loan_desk.api.page_layout import button, hidden, notice, page, who
from loan_desk.api.pages import PROBLEMS, in_words
from loan_desk.api.session import CSRF_FIELD, SESSION_COOKIE, Session, SignedIn
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.clock import EASTERN, SystemClock, show_time
from loan_desk.jobs.decisions import of_ended_jobs
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    MOST_REWORKS,
    ChangeLine,
    ChangeSet,
    LineDecision,
    Refused,
)
from loan_desk.loanbook.values import AmountWithTestValue, NamesValue, TermValue, TextValue
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.printable import printable

router = APIRouter(prefix="/proposals", include_in_schema=False)

DONE_SHOWN = 50
LONGEST_REASON = 2000
SHA256 = "payload_sha256"
COMES_BACK = (KeycloakRefuses, KeycloakUnreachable, ToolCallFailed)  # trying again can help
APPROVE, REJECT, NEVER = "approve", "reject", "never"  # the values of a line's three buttons


def _desk(request: Request) -> Desk:
    return request.app.state.desk


def _token(request: Request) -> str:
    return _desk(request).sessions.csrf_token(request.cookies.get(SESSION_COOKIE, ""))


def _status_for(problem: Exception) -> int:
    if isinstance(problem, Refused):
        return status_of(problem)
    return next(status for kind, status in PROBLEMS.items() if isinstance(problem, kind))


# --- The list ---------------------------------------------------------------------------


@router.get("")
async def show_all(request: Request, session: SignedIn) -> HTMLResponse:
    desk, token = _desk(request), _token(request)
    above = who(session, token)
    try:
        everything = await all_proposals(desk, session)
        ended = await of_ended_jobs(desk.engine, everything)
        open_ones = [
            await look_closer(desk, session, change_set, everything)
            for change_set in sorted(everything, key=lambda s: (s.document_order, s.loan_id))
            if rules.is_undecided(change_set)
            and (not rules.needs_redo(change_set) or change_set.change_set_id in ended)
        ]
    except tuple(PROBLEMS) as problem:
        return page(above + notice(in_words(problem)), status=_status_for(problem))
    again = _to_do_again(everything, ended)
    latest = rules.latest(everything)
    done = [
        s
        for s in everything
        if (s.status == "decided" or (s.status == "no_changes" and s in latest)) and s not in again
    ]
    newest = sorted(done, key=lambda s: s.change_set_id, reverse=True)[:DONE_SHOWN]
    may_approve = await desk.may_approve(session)
    body = Markup("{}<h2>{}</h2>\n{}{}{}").format(
        above,
        "For you to decide" if may_approve else "Waiting for an approver",
        Markup("").join(_open(proposal, token) for proposal in open_ones)
        or Markup("<p>Nothing is waiting for a decision.</p>\n"),
        _section("To be done again", again, lambda s: _with_the_agent(s, ended)),
        _section("Settled", newest, _settled),
    )
    return page(body, looks_again=bool(again) and await _is_moving(desk))


def _to_do_again(everything: Sequence[ChangeSet], ended: Collection[UUID]) -> Sequence[ChangeSet]:
    """What the agent is working on again, or will be. Of a job that has ended, only what a person
    has rejected is left to do, and only until the next job has proposed something for it."""
    settled = {
        (loan_id, document_id)
        for loan_id in {s.loan_id for s in everything}
        for document_id in rules.settled_filings([s for s in everything if s.loan_id == loan_id])
    }
    latest = [s for s in rules.latest(everything) if _filing(s) not in settled]
    alive = {_filing(s) for s in latest if s.change_set_id not in ended}
    return [
        s
        for s in latest
        if (
            s.status == "decided" and _filing(s) not in alive
            if s.change_set_id in ended
            else rules.needs_redo(s) or (s.status == "draft" and s.revision > 1)
        )
    ]


def _filing(change_set: ChangeSet) -> tuple[str, str]:
    return change_set.loan_id, change_set.document_id


async def _is_moving(desk: Desk) -> bool:
    async with desk.engine.connect() as conn:
        return bool(
            await conn.scalar(
                text("SELECT EXISTS (SELECT FROM desk.jobs WHERE state IN ('queued', 'running'))")
            )
        )


def _section(
    title: str, change_sets: Sequence[ChangeSet], tell: Callable[[ChangeSet], str]
) -> Markup:
    if not change_sets:
        return Markup("")
    rows = Markup("").join(
        Markup('<div class="job"><p>{}: {}</p></div>\n').format(_link(s), tell(s))
        for s in change_sets
    )
    return Markup("<h2>{}</h2>\n{}").format(title, rows)


def _link(change_set: ChangeSet) -> Markup:
    return Markup('<a href="/proposals/{}"><strong>{}</strong></a>, {}').format(
        change_set.change_set_id, printable(change_set.document_id), printable(change_set.loan_id)
    )


def _open(proposal: Proposal, token: str) -> Markup:
    change_set = proposal.change_set
    assert change_set.expires_at is not None
    renew = (
        button(f"/proposals/{change_set.change_set_id}/renew", "Renew", token)
        if proposal.can_renew
        else ""
    )
    return Markup(
        '<div class="job"><p>{}: {}</p>\n{}<p class="quiet">Proposed by the agent for {}. {} {}.'
        "</p>\n{}</div>\n"
    ).format(
        _link(change_set),
        _count(len(change_set.lines), "change"),
        Markup("<p>{}</p>\n").format(printable(proposal.why_not)) if proposal.why_not else "",
        printable(change_set.proposed_by_name),
        "Ran out" if change_set.status == "expired" else "To be decided by",
        show_time(change_set.expires_at),
        renew,
    )


def _with_the_agent(change_set: ChangeSet, ended: Collection[UUID]) -> str:
    if change_set.change_set_id in ended:
        return f"{_outcome(change_set)}. The next job for this loan does it again"
    if change_set.status == "decided":
        return f"{_outcome(change_set)}. The agent is asked for something better"
    if change_set.status == "draft":
        return "the agent is working on it again"
    return "part of it builds on something that has changed, so the agent is asked again"


def _settled(change_set: ChangeSet) -> str:
    if change_set.status == "no_changes":
        return "nothing to decide, because the agent proposes no change"
    return _outcome(change_set)


def _outcome(change_set: ChangeSet) -> str:
    statuses = [line.status for line in change_set.lines]
    counts = {
        "written": statuses.count("applied"),
        "rejected": statuses.count("rejected"),
        "out of date": statuses.count("stale"),
    }
    told = ", ".join(f"{number} {words}" for words, number in counts.items() if number)
    return f"{told}, decided by {printable(change_set.decided_by_name)}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


# --- One proposal -----------------------------------------------------------------------


@router.get("/{change_set_id}")
async def show_one(request: Request, session: SignedIn, change_set_id: UUID) -> HTMLResponse:
    return await _show(request, session, change_set_id)


@router.post("/{change_set_id}/decide")
async def decide(request: Request, session: SignedIn, change_set_id: UUID) -> Response:
    desk = _desk(request)
    form = await request.form()
    try:
        proposal = await look_at(desk, session, change_set_id)
        change_set = proposal.change_set
        if change_set.payload_sha256 is None:  # it was never up for a decision
            raise Refused("not_pending", proposal.why_not or "")
        if form.get(SHA256) != change_set.payload_sha256:
            raise Refused(
                "payload_changed",
                "This isn't the proposal that you were shown. Here is the one that is there now.",
            )
        lines, problems = _read_form(change_set, form)
        if problems and not proposal.can_decide:  # whatever is missing, it's no use any more
            raise Refused("not_pending", proposal.why_not or "")
        if problems:
            return await _show(request, session, change_set_id, form=form, problems=problems)
        sent = NewDecision(payload_sha256=change_set.payload_sha256, lines=lines)
        await decide_for(desk, session, change_set_id, sent)
    except NotRecordedYet:
        pass  # the page says so
    except (Refused, *PROBLEMS) as problem:
        return await _show(request, session, change_set_id, problem=problem, form=form)
    return RedirectResponse(f"/proposals/{change_set_id}", status_code=303)


@router.post("/{change_set_id}/renew")
async def renew(request: Request, session: SignedIn, change_set_id: UUID) -> Response:
    form = await request.form()
    try:
        await renew_for(_desk(request), session, change_set_id)
    except (Refused, *PROBLEMS) as problem:
        return await _show(
            request, session, change_set_id, problem=problem, form=form, undone="Not renewed."
        )
    if _typed_fields(form):  # it ran out while somebody was filling it in
        return await _show(request, session, change_set_id, form=form)
    return RedirectResponse(f"/proposals/{change_set_id}", status_code=303)


def _read_form(change_set: ChangeSet, form: FormData) -> tuple[list[LineDecision], dict[UUID, str]]:
    """The answers, and what is wrong with them by line."""
    decisions: list[LineDecision] = []
    problems: dict[UUID, str] = {}
    for line in change_set.lines:
        try:
            decisions.append(_read_answer(line, form))
        except _Missing as missing:
            problems[line.change_id] = str(missing)
    return decisions, problems


class _Missing(Exception):
    """Something has to be added to the form first."""


def _read_answer(line: ChangeLine, form: FormData) -> LineDecision:
    answer, reason, starts = _typed(form, "answer", line), None, None
    if answer != REJECT and answer and _typed(form, "reason", line):
        raise _Missing(
            "You wrote a reason, and that goes with the answer \N{LEFT DOUBLE QUOTATION MARK}"
            "Reject\N{RIGHT DOUBLE QUOTATION MARK}. Choose that, or take the reason out."
        )
    if answer == APPROVE and line.is_conditional:
        try:
            starts = dt.date.fromisoformat(_typed(form, "date", line))
        except ValueError:
            raise _Missing("Say on which day the conditions were met.") from None
        if starts > _today():
            raise _Missing("That day is still to come. Say on which day the conditions were met.")
    elif answer == NEVER and line.is_conditional:
        reason = CONDITIONS_NOT_MET
    elif answer == REJECT:
        reason = _typed(form, "reason", line)
        if not reason:
            raise _Missing("A rejection needs a reason. The agent goes by it.")
        if len(reason) > LONGEST_REASON:
            raise _Missing(f"The reason can have {LONGEST_REASON} characters at most.")
    elif answer != APPROVE:
        raise _Missing("Choose an answer.")
    return LineDecision(
        change_id=line.change_id,
        is_approved=answer == APPROVE,
        effective_from=starts,
        reject_reason=reason,
    )


def _today() -> dt.date:
    return SystemClock().now().astimezone(EASTERN).date()


def _typed_fields(form: FormData | None) -> dict[str, str]:
    """All that a person had filled in, to send it again."""
    return {
        name: value
        for name, value in (form.items() if form else ())
        if isinstance(value, str)
        and (name.startswith(("answer-", "reason-", "date-")) or name == SHA256)
    }


def _typed(form: FormData | None, name: str, line: ChangeLine) -> str:
    value = form.get(f"{name}-{line.change_id}") if form else None
    return printable(value) if isinstance(value, str) else ""


async def _show(
    request: Request,
    session: Session,
    change_set_id: UUID,
    *,
    problem: Exception | None = None,
    form: FormData | None = None,
    problems: dict[UUID, str] | None = None,
    undone: str = "Not recorded.",
) -> HTMLResponse:
    """``form`` is what was typed already, for when it couldn't be recorded."""
    desk, token = _desk(request), _token(request)
    above = who(session, token)
    status = 200 if problem is None else _status_for(problem)
    if problems:
        above += notice("Nothing is recorded yet. Look at the lines below that say why.")
        status = 422
    elif problem is not None:
        above += notice(f"{undone} {in_words(problem)}")
    try:
        proposal = await look_at(desk, session, change_set_id)
    except (Refused, *PROBLEMS) as error:
        if problem is None:
            above += notice(in_words(error))
        typed = _typed_fields(form)
        if typed and isinstance(error, COMES_BACK):
            above += Markup("<p>What you had filled in is still here.</p>\n{}").format(
                button(request.url.path, "Send again", token, first=True, fields=typed)
            )
        return page(above, status=_status_for(error))
    change_set = proposal.change_set
    if form is not None and form.get(SHA256) != change_set.payload_sha256:
        form = None  # those answers were for something else
    body = Markup("{}<h2>{}, {}</h2>\n{}{}").format(
        above,
        printable(change_set.document_id),
        printable(change_set.loan_id),
        _about(
            proposal, token, form, has_ended=bool(await of_ended_jobs(desk.engine, [change_set]))
        ),
        _form(proposal, token, form, problems or {})
        if proposal.can_decide
        else Markup("").join(
            _line(line, _earlier(proposal, line), _decided(change_set, line))
            for line in change_set.lines
        ),
    )
    return page(body, status=status)


def _earlier(proposal: Proposal, line: ChangeLine) -> EarlierTry | None:
    return next((t for t in proposal.earlier_tries if t.change_id == line.change_id), None)


def _about(proposal: Proposal, token: str, form: FormData | None, *, has_ended: bool) -> Markup:
    change_set = proposal.change_set
    told = Markup("<p>{}{}{}</p>\n").format(
        f"The agent proposes {_count(len(change_set.lines), 'change')} after reading this filing. "
        if change_set.lines
        else "",
        f"The agent works for {printable(change_set.proposed_by_name)}, who started the job.",
        f" This is try {change_set.rework_no + 1} of {MOST_REWORKS + 1}."
        if change_set.rework_no and change_set.lines
        else "",
    )
    if proposal.newer is not None:
        told += Markup(
            '<p>The agent has proposed something for this filing since. <a href="/proposals/{}">'
            "Go to the newest proposal</a></p>\n"
        ).format(proposal.newer)
    if proposal.not_recorded:
        told += notice(f"Your last decision wasn't recorded. {proposal.not_recorded}")
    for waiting in proposal.on_their_way:
        told += notice(
            f"{printable(waiting.decided_by)} has decided, and the loan book still has to record "
            f"it. {waiting.problem or 'That happens by itself.'}"
        )
    if change_set.status == "decided":
        assert change_set.decided_at is not None
        what_next = ""
        if rules.needs_redo(change_set):
            what_next = (
                " The job has ended, so the next one for this loan does the rest again."
                if has_ended
                else " The agent is asked for something better for what was rejected."
            )
        told += Markup("<p>{}, {}.{}</p>\n").format(
            _outcome(change_set), show_time(change_set.decided_at), what_next
        )
    elif proposal.why_not:
        told += Markup("<p>{}</p>\n").format(printable(proposal.why_not))
    if proposal.can_decide:
        assert change_set.expires_at is not None
        told += Markup("<p>To be decided by {}.</p>\n").format(show_time(change_set.expires_at))
    for left_out in change_set.left_out:
        told += Markup("<p>Left out: {}, {}, {}. {}</p>\n").format(
            *(printable(words) for words in (left_out.term_label, left_out.facility_name)),
            printable(_value(left_out.new_value)),
            printable(left_out.reason),
        )
    if proposal.can_renew:
        told += button(
            f"/proposals/{change_set.change_set_id}/renew",
            "Renew",
            token,
            first=True,
            fields=_typed_fields(form),
        )
    return told


def _form(
    proposal: Proposal, token: str, form: FormData | None, problems: dict[UUID, str]
) -> Markup:
    change_set = proposal.change_set
    is_last_try = change_set.rework_no >= MOST_REWORKS
    lines = Markup("").join(
        _line(
            line,
            _earlier(proposal, line),
            _answers(line, form, problems.get(line.change_id), is_last_try=is_last_try),
        )
        for line in change_set.lines
    )
    return Markup(
        '<form method="post" action="/proposals/{}/decide">{}{}\n{}'
        '<p class="quiet">What you approve is written to the loan at once, with your name. It '
        "can't be undone. {}</p>\n"
        '<p><button class="first">Record my decision</button></p></form>\n'
    ).format(
        change_set.change_set_id,
        hidden(CSRF_FIELD, token),
        hidden(SHA256, change_set.payload_sha256 or ""),
        lines,
        "What you reject now is dropped, and the job reports it as not written."
        if is_last_try
        else "What you reject goes back to the agent with your reason.",
    )


def _line(line: ChangeLine, earlier: EarlierTry | None, answers: Markup) -> Markup:
    facts: list[tuple[str, object]] = []
    if line.new_facility_quote is not None:
        name = f"{_quoted(line.facility_name)}, with the id {line.facility_id}"
        facts.append(("New facility", f"{name}. {_quoted(line.new_facility_quote)}"))
    facts += [
        ("Value now", _old_value(line)),
        ("New value", _value(line.new_value)),
        ("Applies from", line.effective_from or "only once its conditions are met"),
        (f"Section {line.source_section}", _quoted(line.source_quote)),
    ]
    if line.quotes_deleted_text:
        facts.append(("", "This is deleted text: the filing strikes out words in it."))
    facts.append(("The agent says", line.agent_reason))
    if earlier is not None:
        facts.append(
            (
                "Rejected before",
                f"{_value(earlier.rejected_value)}. {earlier.rejected_by} wrote: "
                f"{_quoted(earlier.reject_reason)}",
            )
        )
    return Markup(
        '<fieldset class="change"><legend>{}, {}</legend>\n<dl>{}</dl>\n{}</fieldset>\n'
    ).format(
        printable(line.term_label),
        printable(line.facility_name),
        Markup("").join(
            Markup("<dt>{}</dt><dd>{}</dd>\n").format(printable(name), printable(value))
            for name, value in facts
        ),
        answers,
    )


def _old_value(line: ChangeLine) -> str:
    old = "none yet" if line.old_value is None else _value(line.old_value)
    note = {
        "pending": ". It still waits for a decision",
        "out_of_date": " when this was proposed. That has changed since",
    }
    return old + note.get(line.old_value_status, "")


def _value(value: TermValue) -> str:
    """Words that the agent chose are in quotes, so that they can't pass for a number or a note."""
    match value:
        case TextValue():
            return _quoted(str(value))
        case NamesValue():
            return ", ".join(_quoted(name) for name in value.names)
        case AmountWithTestValue():
            return f"{value.currency} {value.amount:,f}, {_quoted(value.test)}"
        case _:
            return str(value)


def _quoted(quote: str) -> str:
    """In curly quotes, because the filings use straight ones inside."""
    return f"\N{LEFT DOUBLE QUOTATION MARK}{quote}\N{RIGHT DOUBLE QUOTATION MARK}"


def _answers(
    line: ChangeLine, form: FormData | None, problem: str | None, *, is_last_try: bool
) -> Markup:
    chosen, name = _typed(form, "answer", line), f"answer-{line.change_id}"
    return Markup("{}{}{}{}{}").format(
        Markup('<p class="wrong">{}</p>\n').format(problem) if problem else "",
        _choice(name, APPROVE, "Approve", chosen),
        _date(line, form) if line.is_conditional else "",
        _choice(
            name,
            REJECT,
            "Reject for good: this was the last try"
            if is_last_try
            else "Reject, and have the agent try again",
            chosen,
        )
        + Markup(
            '<label>Why? <textarea name="reason-{}" rows="2" maxlength="{}">{}</textarea></label>\n'
        ).format(line.change_id, LONGEST_REASON, _typed(form, "reason", line)),
        _choice(name, NEVER, "Reject for good: its conditions won't be met", chosen)
        if line.is_conditional
        else "",
    )


def _choice(name: str, value: str, label: str, chosen: str) -> Markup:
    return Markup(
        '<label><input type="radio" name="{}" value="{}" required{}> {}</label>\n'
    ).format(name, value, Markup(" checked") if value == chosen else "", label)


def _date(line: ChangeLine, form: FormData | None) -> Markup:
    return Markup(
        '<label>The conditions were met on <input type="date" name="date-{}" max="{}" value="{}">'
        "</label>\n"
        '<p class="quiet">Not met yet? Leave this proposal undecided. Later filings wait for it.'
        "</p>\n"
    ).format(line.change_id, _today(), _typed(form, "date", line))


def _decided(change_set: ChangeSet, line: ChangeLine) -> Markup:
    if line.status == "applied":
        since = line.decided_effective_from
        words = "Approved, and written." + (f" It applies from {since}." if since else "")
    elif line.status == "rejected" and line.reject_reason == CONDITIONS_NOT_MET:
        words = "Rejected for good: its conditions won't be met."
    elif line.status == "rejected":
        words = f"Rejected: {_quoted(line.reject_reason or '')}"
        if rules.is_rejected_for_good(change_set, line):
            words += " That was the last try."
    elif line.status == "stale":
        words = "Out of date: what it builds on has changed."
    else:
        return Markup("")
    return Markup("<p><strong>{}</strong></p>\n").format(printable(words))
