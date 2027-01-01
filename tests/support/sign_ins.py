"""Sign-ins at the fake Keycloak that are already in the database when a test begins.

``tests/integration/test_sign_in.py`` goes through the pages for them. Other tests don't have to.
"""

import datetime as dt
from typing import Any

from mcp.client.oauth import Tokens

from loan_desk.api.session import Sessions
from loan_desk.auth.oauth_apps import keycloak_client, sign_ins_of
from loan_desk.auth.scopes import RESOURCES, ClientId, ServerName, scopes_at
from loan_desk.db import open_engine
from loan_desk.jobs.queue import ProcrastinateQueue
from loan_desk.jobs.sign_ins import welcome_back
from loan_desk.loanbook.models import Actor
from loan_desk.settings import Settings
from tests.support.fake_keycloak import fake_keycloak


def tokens_from(
    settings: Settings, client_id: ClientId, server: ServerName, answer: dict[str, Any]
) -> Tokens:
    client = keycloak_client(settings, client_id)
    assert client.metadata is not None
    return Tokens(
        access_token=answer["access_token"],
        refresh_token=answer["refresh_token"],
        expires_at=dt.datetime.now(dt.UTC).timestamp() + answer["expires_in"],
        scopes=tuple(answer["scope"].split()),
        requested_scopes=tuple(sorted(scopes_at(client_id, server))),
        authorization_server=client.metadata,
        resource=RESOURCES[server],
        client=client,
        extra={"session_state": answer["session_state"]},
    )


async def let_agent_work_for(settings: Settings, name: str) -> Actor:
    """As the last step of a sign-in does it. Jobs that wait for this go on."""
    subject, shown_name, _ = fake_keycloak().people[name]
    person = Actor(subject=subject, name=shown_name, client_id="desk-agent")
    async with open_engine(settings, "desk_api") as engine:
        app = sign_ins_of(settings, "desk-agent", engine).app
        for server, url in RESOURCES.items():
            answer = fake_keycloak().answer_for(name, "desk-agent", server)
            tokens = tokens_from(settings, "desk-agent", server, answer)
            assert await app.auth(url, user_id=subject).set_tokens(tokens)
        await welcome_back(engine, ProcrastinateQueue(), person)
    return person


async def let_in(settings: Settings, name: str) -> tuple[str, Actor]:
    """A browser session with the sign-in to decide with. Gives its cookie."""
    subject, shown_name, _ = fake_keycloak().people[name]
    person = Actor(subject=subject, name=shown_name, client_id="desk-web")
    ends = dt.datetime.now(dt.UTC) + dt.timedelta(hours=8)
    async with open_engine(settings, "desk_api") as engine:
        cookie, session = await Sessions(engine, settings.tokens_key("desk-web")).begin(
            person, ends
        )
        answer = fake_keycloak().answer_for(name, "desk-web", "loanbook")
        await (
            sign_ins_of(settings, "desk-web", engine)
            .app.auth(RESOURCES["loanbook"], user_id=subject, account=session.session_key)
            .set_tokens(tokens_from(settings, "desk-web", "loanbook", answer))
        )
    return cookie, person
