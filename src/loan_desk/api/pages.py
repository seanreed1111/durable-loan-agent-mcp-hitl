"""The desk in a browser: one page, and the way in and out.

The page is plain HTML with forms, and has no script. Everything that varies goes through
``Markup.format``, which escapes it. A form changes something and then sends the browser back to
the page, so that loading it again repeats nothing.
"""

import base64
import hashlib
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup
from pydantic import TypeAdapter, ValidationError
from starlette.responses import Response

from loan_desk.api.desk import Desk
from loan_desk.api.jobs import JobView, cancel_for, newest_jobs, resume_for, start_for
from loan_desk.api.reception import AskAgain
from loan_desk.api.session import CSRF_FIELD, SESSION_COOKIE, Session, SignedIn
from loan_desk.auth.login import PENDING_LASTS, SignInRefused
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.clock import show_time
from loan_desk.jobs.control import KeyReused, LoanIsBusy, NotYours
from loan_desk.jobs.spend import SpendLimitReached
from loan_desk.jobs.states import MoveRefused, NoSuchJob
from loan_desk.loanbook.models import Id
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.ports import RoleMissing, SignInNeeded

logger = structlog.get_logger()
router = APIRouter(include_in_schema=False)

PENDING_COOKIE = "desk_sign_in"
PENDING_PATH = "/oauth"  # so that no other request carries it
JOBS_SHOWN = 20
LOOK_AGAIN_SECONDS = 3

# What a form can run into that the person can read and do something about.
PROBLEMS: dict[type[Exception], int] = {
    KeycloakRefuses: 503,
    KeycloakUnreachable: 503,
    KeyReused: 409,
    LoanIsBusy: 409,
    MoveRefused: 409,
    NoSuchJob: 404,
    NotYours: 403,
    RoleMissing: 403,
    SignInNeeded: 401,
    SpendLimitReached: 409,
    ToolCallFailed: 503,
}

STYLE = """
body { font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 2rem auto; padding: 0 1rem;
       color: #1d2530; background: #fff; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.15rem; margin-top: 2rem; }
form { display: inline; } input { font: inherit; padding: .3rem .5rem; }
button, .button { font: inherit; padding: .35rem .8rem; border: 1px solid #2a5bd7; color: #2a5bd7;
       background: #fff; border-radius: .3rem; cursor: pointer; text-decoration: none; }
.first { background: #2a5bd7; color: #fff; }
.job { border-top: 1px solid #d5dbe3; padding: .8rem 0; } .job p { margin: .2rem 0; }
.quiet { color: #55606e; font-size: .9rem; }
.notice { border-left: .3rem solid #c77700; background: #fff7e8; padding: .6rem .9rem; }
@media (prefers-color-scheme: dark) {
  body { color: #e4e8ee; background: #14181e; } button, .button { background: #14181e;
  color: #8fb0ff; border-color: #8fb0ff; } .first { background: #2a5bd7; color: #fff; }
  .job { border-color: #333c48; } .quiet { color: #a3adba; } .notice { background: #2b2414; }
  input { background: #1d232b; color: inherit; border: 1px solid #4a5563; } }
"""
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()

_PAGE = Markup(
    """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Loan amendment desk</title>
<meta name="viewport" content="width=device-width">{again}<style>{style}</style></head>
<body><h1>Loan amendment desk</h1>
{body}
</body></html>
"""
)


def page_headers(issuer: str) -> dict[str, str]:
    """No script, no picture and nothing from elsewhere, and nobody can put the page in a frame. A
    form may only go to the desk, which can send the browser on to Keycloak."""
    keycloak = "/".join(issuer.split("/")[:3])
    return {
        "Content-Security-Policy": f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; "
        f"form-action 'self' {keycloak}; frame-ancestors 'none'; base-uri 'none'",
        # Not no-referrer: with that, the browser wouldn't say either where a form came from.
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    }


def _desk(request: Request) -> Desk:
    return request.app.state.desk


def _page(body: Markup, *, status: int = 200, looks_again: bool = False) -> HTMLResponse:
    again = Markup('<meta http-equiv="refresh" content="{}">').format(LOOK_AGAIN_SECONDS)
    return HTMLResponse(
        _PAGE.format(again=again if looks_again else "", style=Markup(STYLE), body=body),
        status_code=status,
    )


def _notice(words: object) -> Markup:
    return Markup('<p class="notice">{}</p>\n').format(words)


def signed_out_page(problem: object = None, *, status: int = 200) -> HTMLResponse:
    return _page(
        Markup("{}{}").format(
            _notice(problem) if problem else "",
            Markup(
                "<p>An agent reads a loan's filings and proposes changes. Nothing is written to "
                "the loan until a person approves it.</p>\n"
                '<p><a class="button first" href="/sign-in">Sign in</a></p>\n'
                '<p class="quiet">You go to Keycloak for this, and it asks for your password. The '
                "desk never sees it.</p>"
            ),
        ),
        status=status,
    )


# --- In and out -------------------------------------------------------------------------


@router.get("/sign-in")
async def begin(request: Request) -> Response:
    return _to_keycloak(*_desk(request).reception.login.begin())


@router.get("/oauth/callback")
async def come_back(
    request: Request,
    desk_sign_in: Annotated[str | None, Cookie()] = None,
    desk_session: Annotated[str | None, Cookie()] = None,
) -> Response:
    try:
        result = await _desk(request).reception.let_in(
            desk_sign_in, request.query_params, desk_session
        )
    except SignInRefused as refused:
        return _forget_pending(signed_out_page(f"You aren't signed in. {refused}", status=400))
    except (KeycloakRefuses, KeycloakUnreachable) as error:
        return _forget_pending(signed_out_page(f"You aren't signed in. {error}", status=503))
    if isinstance(result, AskAgain):
        return _to_keycloak(result.address, result.cookie)
    answer = _forget_pending(RedirectResponse(result.next_address, status_code=303))
    # Until the browser closes, or Keycloak's sign-in ends, whichever is first.
    answer.set_cookie(SESSION_COOKIE, result.cookie, httponly=True, samesite="lax", path="/")
    return answer


@router.get("/oauth/{issuer_hash}/callback")
async def come_back_for_the_agent(
    request: Request, session: SignedIn, issuer_hash: str
) -> Response:
    desk = _desk(request)
    query = request.scope["query_string"].decode("latin-1")
    try:
        further = await desk.reception.let_agent_in(
            session, f"{desk.url}/oauth/{issuer_hash}/callback?{query}"
        )
    except SignInRefused as refused:
        problem = f"{refused} The agent can't work for you until you sign in again."
        return await _home(request, session, problem, status=400)
    except (KeycloakRefuses, KeycloakUnreachable) as error:
        return await _home(request, session, error, status=503)
    return RedirectResponse(further or "/", status_code=303)


@router.post("/sign-out")
async def sign_out(request: Request, session: SignedIn) -> Response:
    keycloak_knows = await _desk(request).reception.sign_out(session)
    page = signed_out_page(
        "You are signed out."
        if keycloak_knows
        else "You are signed out here, but Keycloak couldn't be told. It may let this browser in "
        "again without a password, so close the browser if others use it."
    )
    page.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", path="/")
    return page


@router.post("/sign-in-again")
async def sign_in_again(request: Request, session: SignedIn) -> Response:
    """Ends the old sign-in first. Otherwise Keycloak would just go on with it, and it would end
    when it was going to end anyway."""
    reception = _desk(request).reception
    await reception.sign_out(session)
    answer = _to_keycloak(*reception.login.begin())
    answer.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", path="/")
    return answer


def _to_keycloak(address: str, cookie: str) -> Response:
    answer = RedirectResponse(address, status_code=303)
    answer.set_cookie(
        PENDING_COOKIE,
        cookie,
        max_age=int(PENDING_LASTS.total_seconds()),
        httponly=True,
        samesite="lax",
        path=PENDING_PATH,
    )
    return answer


def _forget_pending[R: Response](answer: R) -> R:
    answer.delete_cookie(PENDING_COOKIE, httponly=True, samesite="lax", path=PENDING_PATH)
    return answer


# --- The page ---------------------------------------------------------------------------


@router.get("/")
async def home(
    request: Request, desk_session: Annotated[str | None, Cookie()] = None
) -> HTMLResponse:
    session = await _desk(request).session_of(desk_session)
    if session is None:
        return signed_out_page()
    return await _home(request, session)


@router.post("/start-job")
async def start(request: Request, session: SignedIn) -> Response:
    form = await request.form()
    try:
        loan_id = TypeAdapter(Id).validate_python(form.get("loan_id"))
        key = str(TypeAdapter(UUID).validate_python(form.get("key")))
    except ValidationError:
        problem = "A loan's id has only small letters, digits, hyphens and underscores."
        return await _home(request, session, problem, status=422)
    try:
        await start_for(_desk(request), session, loan_id, key)
    except tuple(PROBLEMS) as problem:
        return await _home(request, session, problem)
    return RedirectResponse("/", status_code=303)


@router.post("/resume-job")
async def resume(request: Request, session: SignedIn) -> Response:
    return await _change_job(request, session, resume_for)


@router.post("/cancel-job")
async def cancel(request: Request, session: SignedIn) -> Response:
    return await _change_job(request, session, cancel_for)


async def _change_job(
    request: Request, session: Session, change: Callable[[Desk, Session, UUID], Awaitable[None]]
) -> Response:
    try:
        job_id = TypeAdapter(UUID).validate_python((await request.form()).get("job_id"))
        await change(_desk(request), session, job_id)
    except ValidationError:
        return await _home(request, session, "There is no such job.", status=404)
    except tuple(PROBLEMS) as problem:
        return await _home(request, session, problem)
    return RedirectResponse("/", status_code=303)


async def _home(
    request: Request, session: Session, problem: object = None, *, status: int | None = None
) -> HTMLResponse:
    desk = _desk(request)
    if isinstance(problem, Exception) and status is None:
        status = next(code for kind, code in PROBLEMS.items() if isinstance(problem, kind))
    token = desk.sessions.csrf_token(request.cookies.get(SESSION_COOKIE, ""))
    jobs = await newest_jobs(desk, JOBS_SHOWN)
    body = Markup("{}{}{}<h2>Jobs</h2>\n{}").format(
        _who(session, token),
        _notice(problem) if problem else "",
        await _start_form(desk, session, token),
        _job_list(jobs, session, token),
    )
    is_moving = any(job.state in ("queued", "running") for job in jobs)
    # Not after a problem: the page that comes next wouldn't say it any more.
    return _page(body, status=status or 200, looks_again=is_moving and not problem)


def _button(
    action: str, label: str, token: str, *, first: bool = False, **fields: object
) -> Markup:
    hidden = Markup("").join(
        Markup('<input type="hidden" name="{}" value="{}">').format(name, value)
        for name, value in {CSRF_FIELD: token, **fields}.items()
    )
    return Markup('<form method="post" action="{}">{}<button{}>{}</button></form>\n').format(
        action, hidden, Markup(' class="first"') if first else "", label
    )


def _who(session: Session, token: str) -> Markup:
    return Markup(
        "<p>Signed in as <strong>{}</strong> until {}. {}</p>\n"
        '<p class="quiet">Signing out also ends what you let the agent do. A job of yours that '
        "isn't finished then waits until you are back.</p>\n"
    ).format(session.name, show_time(session.expires_at), _button("/sign-out", "Sign out", token))


async def _start_form(desk: Desk, session: Session, token: str) -> Markup:
    try:
        await desk.check_agent_can_work(session)
    except RoleMissing as missing:
        return Markup("<p>{}</p>\n").format(missing)
    except SignInNeeded as needed:
        return Markup("{}<p>{}</p>\n").format(
            _notice(f"The agent can't work for you now. {needed}"),
            _button("/sign-in-again", "Sign in again", token, first=True),
        )
    except (KeycloakRefuses, KeycloakUnreachable) as error:
        return _notice(error)
    return Markup(
        "<h2>Start a job</h2>\n"
        '<form method="post" action="/start-job">'
        '<input type="hidden" name="{}" value="{}"><input type="hidden" name="key" value="{}">'
        '<label>Loan <input name="loan_id" value="tiny-loan" required maxlength="100"></label> '
        '<button class="first">Start</button></form>\n'
        '<p class="quiet">The agent goes through the loan\'s filings and proposes changes, for '
        "you. Somebody else has to approve them.</p>\n"
    ).format(CSRF_FIELD, token, uuid4())


def _job_list(jobs: Sequence[JobView], session: Session, token: str) -> Markup:
    if not jobs:
        return Markup("<p>There are none yet.</p>\n")
    return Markup("").join(_job(job, session, token) for job in jobs)


def _job(job: JobView, session: Session, token: str) -> Markup:
    is_theirs = job.started_by_id == session.subject
    buttons = Markup("")
    if is_theirs and job.state in ("waiting_for_person", "failed"):
        buttons += _button("/resume-job", "Resume", token, job_id=job.job_id)
    if is_theirs and job.state not in ("succeeded", "cancelled"):
        buttons += _button("/cancel-job", "Cancel", token, job_id=job.job_id)
    done = sum(filing.state == "submitted" for filing in job.filings)
    return Markup(
        '<div class="job"><p><strong>{}</strong>: {}</p>\n{}'
        '<p class="quiet">Started by {}, {}. Filings done: {} of {}. '
        '<a href="/jobs/{}">All about it, as JSON</a></p>\n{}</div>\n'
    ).format(
        job.loan_id,
        _standing(job, session),
        Markup("<p>{}</p>\n").format(job.problem) if job.problem else "",
        job.started_by,
        show_time(job.created_at),
        done,
        len(job.filings) or "?",
        job.job_id,
        buttons,
    )


def _standing(job: JobView, session: Session) -> str:
    is_theirs = job.started_by_id == session.subject
    if is_theirs and session.is_analyst is False and "sign_in" in job.waiting_for:
        return "waits for you to sign in with the role analyst. You don't have it any more"
    who = "you" if is_theirs else job.started_by
    waits_for = {
        "approval": "for an approver, in a terminal: uv run desk demo review --as bob",
        "question": "for an answer",
        "sign_in": f"for {who} to sign in again. Then it goes on by itself",
        "spend_limit": "at a spending limit",
    }
    if job.waiting_for:
        return "waits " + " and ".join(waits_for[reason] for reason in job.waiting_for)
    return {"queued": "waits for a worker", "running": "the agent is at work"}.get(
        job.state, job.state
    )
