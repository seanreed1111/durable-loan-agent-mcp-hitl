"""How every page of the desk looks, and what it may do in a browser.

The pages are plain HTML with forms, and have no script. Everything that varies goes through
``Markup.format``, which escapes it. So text from a filing, from the agent or from a person can't
become a part of the page.
"""

import base64
import hashlib
from collections.abc import Mapping

from fastapi.responses import HTMLResponse
from markupsafe import Markup

from loan_desk.api.session import CSRF_FIELD, Session
from loan_desk.clock import show_time
from loan_desk.printable import printable

LOOK_AGAIN_SECONDS = 3

STYLE = """
body { font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 2rem auto; padding: 0 1rem;
       color: #1d2530; background: #fff; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.15rem; margin-top: 2rem; }
form { display: inline; } input, textarea { font: inherit; padding: .3rem .5rem; }
textarea { width: 100%; box-sizing: border-box; }
button, .button { font: inherit; padding: .35rem .8rem; border: 1px solid #2a5bd7; color: #2a5bd7;
       background: #fff; border-radius: .3rem; cursor: pointer; text-decoration: none; }
.first { background: #2a5bd7; color: #fff; }
.job { border-top: 1px solid #d5dbe3; padding: .8rem 0; } .job p { margin: .2rem 0; }
.quiet { color: #55606e; font-size: .9rem; }
.change { border: 1px solid #d5dbe3; border-radius: .3rem; margin: 1rem 0; padding: .6rem 1rem; }
.change legend { font-weight: 600; } .change label { display: block; margin: .3rem 0; }
.change p { margin: .5rem 0; } .wrong { color: #a4262c; }
dl { display: grid; grid-template-columns: 9rem 1fr; gap: .3rem 1rem; margin: .5rem 0; }
dt { color: #55606e; } dd { margin: 0; overflow-wrap: anywhere; }
.notice { border-left: .3rem solid #c77700; background: #fff7e8; padding: .6rem .9rem; }
@media (prefers-color-scheme: dark) {
  body { color: #e4e8ee; background: #14181e; } button, .button { background: #14181e;
  color: #8fb0ff; border-color: #8fb0ff; } .first { background: #2a5bd7; color: #fff; }
  .job { border-color: #333c48; } .quiet { color: #a3adba; } .notice { background: #2b2414; }
  .change { border-color: #333c48; } dt { color: #a3adba; } .wrong { color: #ff9a9a; }
  input, textarea { background: #1d232b; color: inherit; border: 1px solid #4a5563; } }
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

_WAYS = Markup(
    '<p><a href="/">Jobs</a> | <a href="/questions">Questions</a> | '
    '<a href="/proposals">Proposals</a></p>\n'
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


def page(body: Markup, *, status: int = 200, looks_again: bool = False) -> HTMLResponse:
    again = Markup('<meta http-equiv="refresh" content="{}">').format(LOOK_AGAIN_SECONDS)
    return HTMLResponse(
        _PAGE.format(again=again if looks_again else "", style=Markup(STYLE), body=body),
        status_code=status,
    )


def notice(words: object) -> Markup:
    return Markup('<p class="notice">{}</p>\n').format(printable(words))


def quoted(words: object) -> str:
    """Words of a filing, of the agent or of a person, so that they can't pass for the desk's. Curly
    quotes inside become straight ones, or the words could end the quote and go on outside it."""
    inside = printable(words).translate(dict.fromkeys(map(ord, "\u201c\u201d\u201e\u201f"), '"'))
    return f"\N{LEFT DOUBLE QUOTATION MARK}{inside}\N{RIGHT DOUBLE QUOTATION MARK}"


def problem_page(problem: str, *, status: int) -> HTMLResponse:
    """For a request that led nowhere. Whoever sent it may well be signed in."""
    return page(
        notice(problem) + _WAYS,
        status=status,
    )


def signed_out_page(problem: object = None, *, status: int = 200) -> HTMLResponse:
    return page(
        Markup("{}{}").format(
            notice(problem) if problem else "",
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


def button(
    action: str,
    label: str,
    token: str,
    *,
    first: bool = False,
    fields: Mapping[str, str] | None = None,
) -> Markup:
    sent = Markup("").join(
        hidden(name, value) for name, value in {CSRF_FIELD: token, **(fields or {})}.items()
    )
    return Markup('<form method="post" action="{}">{}<button{}>{}</button></form>\n').format(
        action, sent, Markup(' class="first"') if first else "", label
    )


def hidden(name: str, value: str) -> Markup:
    return Markup('<input type="hidden" name="{}" value="{}">').format(name, value)


def who(session: Session, token: str) -> Markup:
    """Above every page: who has signed in, and the way to the other pages."""
    return Markup("<p>Signed in as <strong>{}</strong> until {}. {}</p>\n{}").format(
        printable(session.name),
        show_time(session.expires_at),
        button("/sign-out", "Sign out", token),
        _WAYS,
    )
