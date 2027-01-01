"""The real Keycloak, started from the realm file that Compose uses.

What the servers make of a token is tested in ``test_access.py``, with tokens from a stand-in. This
checks that Keycloak gives the tokens that the stand-in says it does, and that the servers take
them. It also goes through the desk's own pages, with Keycloak's login page in between.
"""

import asyncio
import time
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
from pydantic import SecretStr
from testcontainers.core.container import DockerContainer

from loan_desk.agent.options import ServerUrls
from loan_desk.api.app import serve_api
from loan_desk.api.session import CSRF_HEADER
from loan_desk.auth.login import Login
from loan_desk.auth.oauth_apps import sign_ins_of
from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ClientId, Scope, ServerName
from loan_desk.auth.verifier import KeycloakVerifier, SigningKeys
from loan_desk.clock import SystemClock
from loan_desk.db import open_engine
from loan_desk.jobs.states import create_job
from loan_desk.loanbook.models import Actor
from loan_desk.mcp_servers.serving import serve_filings, serve_loan_book
from loan_desk.ports import SignInNeeded
from loan_desk.settings import DESK_NAME, Settings
from tests.contracts import check_token_source
from tests.integration.conftest import Desk
from tests.integration.test_access import (
    EVERY_SCOPE,
    check_what_a_token_reaches,
    question,
    tools_with,
)
from tests.support import LOAN, ROOT, ZOE, free_port
from tests.support.browser import Browser
from tests.support.desk_sign_in import main as at_the_desk
from tests.support.desk_sign_in import sign_in_at_the_desk
from tests.support.keycloak_sign_in import SignInFailed, sign_in
from tests.support.keycloak_sign_in import main as at_keycloak

pytestmark = pytest.mark.integration

IMAGE = "keycloak/keycloak:26.8.4"  # the same as compose.yaml
PASSWORD = "demo-FAKEFAKEFAKE"
# The plan's table: who can have what, and through which program.
CAN_HAVE: dict[tuple[str, ClientId], set[Scope]] = {
    ("alice", "desk-agent"): {"filings:read", "loanbook:read", "loanbook:propose"},
    ("alice", "desk-web"): {"filings:read", "loanbook:read"},
    ("bob", "desk-agent"): {"filings:read", "loanbook:read"},
    ("bob", "desk-web"): {"filings:read", "loanbook:read", "loanbook:approve"},
}
EVERYBODY = pytest.mark.parametrize(("person", "client_id"), CAN_HAVE)


@pytest.fixture(scope="module")
def running() -> Generator[Settings]:
    """Keycloak, on a free port. The port is part of its name, so it has to be known before. So is
    the port of the desk, because Keycloak only sends people back to there."""
    port = free_port()
    settings = Settings.model_validate(
        {
            "keycloak_port": port,
            "api_port": free_port(),
            "agent_client_secret": "agent-FAKEFAKEFAKE",
            "web_client_secret": "web-FAKEFAKEFAKE",
            "demo_password": PASSWORD,
        }
    )
    container = (
        DockerContainer(IMAGE)
        .with_command("start-dev --import-realm")
        .with_volume_mapping(
            str(ROOT / "deploy" / "keycloak"), "/opt/keycloak/data/import", mode="ro"
        )
        .with_env("KC_HOSTNAME", settings.sign_in_issuer.removesuffix("/realms/desk"))
        .with_env("DESK_AGENT_CLIENT_SECRET", "agent-FAKEFAKEFAKE")
        .with_env("DESK_WEB_CLIENT_SECRET", "web-FAKEFAKEFAKE")
        .with_env("DESK_DEMO_PASSWORD", PASSWORD)
        .with_env("DESK_API_PORT", str(settings.api_port))
        .with_bind_ports(8080, port)
    )
    with container:
        deadline = time.monotonic() + 180  # it needs about 15 seconds, and more when it's cold
        while not _is_up(settings):
            assert time.monotonic() < deadline, container.get_logs()
            time.sleep(0.5)
        yield settings


def _is_up(settings: Settings) -> bool:
    try:
        return httpx2.get(settings.keycloak_url, trust_env=False, timeout=5).status_code == 200
    except httpx2.TransportError:
        return False


@pytest.fixture
async def site(desk: Desk, running: Settings) -> AsyncGenerator[Settings]:
    """The desk with this Keycloak. The servers know no other either."""
    changes = running.model_dump(
        include={"keycloak_port", "api_port", "demo_password"}  # the secrets are the same
    )
    settings = desk.settings.model_copy(update=changes)
    async with serve_filings(settings) as filings, serve_loan_book(settings) as loan_book:
        settings = settings.model_copy(update={"filings_url": filings, "loanbook_url": loan_book})
        async with serve_api(settings, settings.api_port):
            yield settings


def claims_of(token: str) -> dict[str, Any]:
    return jwt.decode(token, options={"verify_signature": False})


def refresh(settings: Settings, client_id: ClientId, token: str, scope: str) -> dict[str, Any]:
    return httpx2.post(
        f"{settings.keycloak_url}/protocol/openid-connect/token",
        auth=(client_id, settings.client_secret(client_id).get_secret_value()),
        data={"grant_type": "refresh_token", "refresh_token": token, "scope": scope},
        trust_env=False,
    ).json()


# --- What Keycloak gives ----------------------------------------------------------------


@EVERYBODY
def test_each_person_gets_only_what_their_role_and_the_program_allow(
    running: Settings, person: str, client_id: ClientId
) -> None:
    """Each scope is asked for alone, at the login page and again with the refresh token."""
    whole = sign_in(running, person, client_id)
    assert set(whole["scope"].split()) == CAN_HAVE[person, client_id]
    for scope in EVERY_SCOPE:
        if scope not in CLIENT_SCOPES[client_id]:  # for nobody, whatever their role
            with pytest.raises(SignInFailed, match="invalid_scope"):
                sign_in(running, person, client_id, scopes=frozenset({scope}))
            refused = refresh(running, client_id, whole["refresh_token"], scope)
            assert refused["error"] == "invalid_scope"
            continue
        granted = {scope} & CAN_HAVE[person, client_id]
        for answer in (
            sign_in(running, person, client_id, scopes=frozenset({scope})),
            refresh(running, client_id, whole["refresh_token"], scope),
        ):
            claims = claims_of(answer["access_token"])
            assert set(claims["scope"].split()) == granted
            assert claims["azp"] == client_id
            assert claims["preferred_username"] == person
            assert claims.get("aud") == (
                RESOURCES["filings" if scope == "filings:read" else "loanbook"] if granted else None
            )
            assert claims["exp"] - claims["iat"] == 30 * 60


@EVERYBODY
async def test_the_servers_let_each_token_do_what_the_plan_says(
    desk: Desk, running: Settings, person: str, client_id: ClientId
) -> None:
    settings = desk.settings.model_copy(update={"keycloak_port": running.keycloak_port})
    whole = sign_in(running, person, client_id)
    async with serve_filings(settings) as filings, serve_loan_book(settings) as loan_book:
        servers = ServerUrls(filings=filings, loan_book=loan_book)
        names: tuple[ServerName, ...] = ("filings", "loanbook")
        for server in names:
            may = CAN_HAVE[person, client_id]
            here = {scope for scope in may if scope.startswith(f"{server}:")}
            token = refresh(running, client_id, whole["refresh_token"], " ".join(here))
            value = token["access_token"]
            await check_what_a_token_reaches(servers, value, server, tools_with(server, may))
            for wrong, why in (
                (value, "made out to the other server"),
                (whole["access_token"], "good at both"),
                (whole["refresh_token"], "a refresh token"),
            ):
                url = {"filings": loan_book, "loanbook": filings}[server]
                async with httpx2.AsyncClient(trust_env=False) as http:
                    refused = await http.post(
                        url,
                        json=question("tools/list"),
                        headers={"Authorization": f"Bearer {wrong}"},
                    )
                assert refused.status_code == 401, why


def test_there_is_no_way_round_the_login_page(running: Settings) -> None:
    endpoint = f"{running.keycloak_url}/protocol/openid-connect"
    with httpx2.Client(trust_env=False) as http:
        for client_id, secret in (
            ("desk-agent", "agent-FAKEFAKEFAKE"),
            ("desk-web", "web-FAKEFAKEFAKE"),
        ):
            for grant in (
                {"grant_type": "password", "username": "bob", "password": PASSWORD},
                {"grant_type": "client_credentials"},
            ):
                body = {**grant, "scope": "loanbook:read"}
                refused = http.post(f"{endpoint}/token", auth=(client_id, secret), data=body)
                assert refused.json()["error"] == "unauthorized_client"
            ask = {"response_type": "code", "client_id": client_id, "scope": "loanbook:read"}
            own = {**ask, "redirect_uri": f"{running.desk_url}/oauth/callback"}
            without_pkce = http.get(f"{endpoint}/auth", params=own)
            assert "error=invalid_request" in without_pkce.headers["location"]
            for elsewhere in (
                "http://evil.example/oauth/callback",
                "http://desk.localhost:9/oauth/callback",
                f"{running.desk_url}/",
                f"{running.desk_url}/jobs",
                f"{running.desk_url}/oauth/../jobs",
                f"{running.desk_url}@evil.example/oauth/callback",
            ):
                refused = http.get(f"{endpoint}/auth", params={**ask, "redirect_uri": elsewhere})
                assert refused.status_code == 400, elsewhere
        # Keycloak brings a program of its own that takes a password. It gets none of our scopes.
        for scope in EVERY_SCOPE:
            body = {
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "bob",
                "password": PASSWORD,
                "scope": scope,
            }
            assert http.post(f"{endpoint}/token", data=body).json()["error"] == "invalid_scope"
        # Nobody can register a program of their own, with our scopes or without.
        for extra in ({}, {"scope": "loanbook:approve"}):
            new = {"client_name": "x", "redirect_uris": ["http://evil.example/cb"], **extra}
            address = f"{running.keycloak_url}/clients-registrations/openid-connect"
            assert http.post(address, json=new).status_code in (401, 403)


def test_a_wrong_password_or_secret_doesnt_get_in(running: Settings) -> None:
    with pytest.raises(SignInFailed, match="doesn't take this name and password"):
        sign_in(running, "alice", "desk-agent", password=SecretStr("wrong-FAKEFAKEFAKE"))
    wrong = running.model_copy(update={"agent_client_secret": running.web_client_secret})
    with pytest.raises(SignInFailed, match="gives desk-agent no token"):
        sign_in(wrong, "alice", "desk-agent")


# --- What our programs make of it -------------------------------------------------------


async def test_alice_signs_in_at_the_desk_and_out_again(site: Settings, desk: Desk) -> None:
    async with Browser.for_desk(site) as browser:
        await sign_in_at_the_desk(browser, site, "alice")
        assert "Signed in as alice until" in browser.shows()
        assert "Start" in browser.buttons()
        # Keycloak asked for her password once, and she saw nothing of the two steps after that.
        assert len([address for address in browser.went if "/callback?" in address]) == 3
        assert len([a for a in browser.went if "/protocol/openid-connect/auth?" in a]) == 2

        # This id is in the loan book, so it has to be the same in every new container.
        alice = Actor(
            subject="a11ce000-0000-4000-8000-000000000001", name="alice", client_id="desk-agent"
        )
        async with (
            open_engine(site, "desk_worker") as one,
            open_engine(site, "desk_worker") as other,
        ):
            sources = [sign_ins_of(site, "desk-agent", engine).of(alice) for engine in (one, other)]
            await check_token_source(sources[0], alice)
            # Two workers that both need a new token end up with the same one.
            old = await sources[0].token("filings")
            for source in sources:
                source.drop("filings", old)
            new = await asyncio.gather(*(source.token("filings") for source in sources))
            assert new[0].value == new[1].value != old.value

            await browser.press("Start")
            assert "tiny-loan : waits for a worker" in browser.shows()
            await browser.press("Sign out")
            assert "You are signed out." in browser.shows()
            for source in sources:
                with pytest.raises(SignInNeeded, match="alice isn't signed in for desk-agent"):
                    await source.token("filings")
        await browser.follow("Sign in")
        assert browser.address.startswith(site.sign_in_issuer)
        assert "Sign In" in str(browser.page.text)  # it asks for the password again


async def test_a_sign_in_that_was_ended_at_keycloak_gives_no_more_tokens(
    site: Settings, desk: Desk
) -> None:
    async with Browser.for_desk(site) as browser, open_engine(site, "desk_api") as engine:
        await sign_in_at_the_desk(browser, site, "alice")
        (session,) = await desk.rows("SELECT session_key, subject FROM desk.web_sessions")
        web = sign_ins_of(site, "desk-web", engine).app.auth(
            RESOURCES["loanbook"], user_id=session["subject"], account=session["session_key"]
        )
        tokens = await web.get_tokens()
        assert tokens is not None
        assert tokens.refresh_token is not None
        await Login(site, SigningKeys(site.keycloak_url, SystemClock()), SystemClock()).end(
            tokens.refresh_token
        )
        # That was desk-web's token, and it ends what came of the same password for desk-agent too.
        alice = Actor(subject=session["subject"], name="alice", client_id="desk-agent")
        source = sign_ins_of(site, "desk-agent", engine).of(alice)
        source.drop("filings", await source.token("filings"))
        with pytest.raises(SignInNeeded, match="The sign-in of alice has ended"):
            await source.token("filings")


async def test_bob_signs_in_to_decide_and_gets_nothing_for_the_agent(
    site: Settings, desk: Desk
) -> None:
    async with Browser.for_desk(site) as browser, open_engine(site, "desk_api") as engine:
        await sign_in_at_the_desk(browser, site, "bob")
        assert "bob can't have the agent work: that needs the role analyst" in browser.shows()
        assert browser.buttons() == ["Sign out"]
        tokens = await desk.count("desk.agent_oauth_values WHERE store_key ~ 'tokens'")
        assert tokens == 0
        (session,) = await desk.rows("SELECT session_key, subject FROM desk.web_sessions")
        bob = Actor(subject=session["subject"], name="bob", client_id="desk-web")
        web = sign_ins_of(site, "desk-web", engine, account=session["session_key"])
        token = await web.of(bob).token("loanbook")
        assert set(claims_of(token.value.get_secret_value())["scope"].split()) == {
            "loanbook:approve",
            "loanbook:read",
            "openid",
        }


async def test_bob_decides_in_the_browser_and_alice_cant(site: Settings, desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    async with desk.owner.begin() as conn:  # the desk knows a loan by its jobs
        await create_job(conn, ZOE, LOAN, "another")
    page = f"{site.desk_url}/proposals/{agreement.change_set_id}"
    async with Browser.for_desk(site) as alice, Browser.for_desk(site) as bob:
        await sign_in_at_the_desk(alice, site, "alice")
        await alice.open(page)
        assert "Deciding takes the role approver, which alice doesn't have." in alice.shows()
        assert alice.buttons() == ["Sign out"]
        await sign_in_at_the_desk(bob, site, "bob")
        await bob.open(page)
        answers = {f"answer-{line.change_id}": "approve" for line in agreement.lines}
        wrong = agreement.lines[2].change_id
        answers |= {f"answer-{wrong}": "reject", f"reason-{wrong}": "A zero too many."}
        await bob.press("Record my decision", **answers)
        assert "2 written, 1 rejected, decided by bob" in bob.shows()
    rows = await desk.rows("SELECT DISTINCT approved_by_name FROM loanbook.term_versions")
    assert [row["approved_by_name"] for row in rows] == ["bob"]


async def test_somebody_else_at_keycloak_doesnt_become_the_agents_person(
    site: Settings, desk: Desk
) -> None:
    """Alice's desk session with Bob's sign-in at Keycloak, both in one browser."""
    async with Browser.for_desk(site) as bobs, Browser.for_desk(site) as browser:
        await sign_in_at_the_desk(bobs, site, "bob")
        await sign_in_at_the_desk(browser, site, "alice")
        kept = {name: value for name, value in browser.cookies.items() if name[0] == DESK_NAME}
        keycloaks = {n: value for n, value in bobs.cookies.items() if n[0] != DESK_NAME}
        async with open_engine(site, "desk_api") as engine:
            (session,) = await desk.rows("SELECT * FROM desk.web_sessions WHERE name = 'alice'")
            app = sign_ins_of(site, "desk-agent", engine).app
            before = await app.auth(RESOURCES["filings"], user_id=session["subject"]).get_tokens()
            begun = await app.auth(
                RESOURCES["filings"], user_id=session["subject"]
            ).start_authorization(session_id=session["session_key"])
            browser.cookies = kept | keycloaks
            await browser.open(begun.url)
            assert browser.page.status_code == 400
            assert "at Keycloak as somebody else" in browser.shows()
            after = await app.auth(RESOURCES["filings"], user_id=session["subject"]).get_tokens()
            assert after == before


async def test_the_verifier_takes_nothing_but_an_access_token(running: Settings) -> None:
    keys = SigningKeys(running.keycloak_url, SystemClock())
    answer = sign_in(running, "alice", "desk-agent", scopes=frozenset({"openid", "loanbook:read"}))
    verifier = KeycloakVerifier("loanbook", running.sign_in_issuer, keys)
    assert await verifier.verify_token(answer["access_token"]) is not None
    assert await verifier.verify_token(answer["id_token"]) is None
    assert await verifier.verify_token(answer["refresh_token"]) is None


async def test_the_scripts_that_sign_the_demo_people_in(
    site: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    env = tmp_path / ".env"
    env.write_text(
        f"DESK_KEYCLOAK_PORT={site.keycloak_port}\n"
        f"DESK_API_PORT={site.api_port}\n"
        "DESK_AGENT_CLIENT_SECRET=agent-FAKEFAKEFAKE\n"
        "DESK_WEB_CLIENT_SECRET=web-FAKEFAKEFAKE\n"
        f"DESK_DEMO_PASSWORD={PASSWORD}\n"
    )
    monkeypatch.chdir(tmp_path)

    async def run(program: Any, *arguments: str) -> tuple[int, str, str]:
        """In a thread, because the desk that it needs runs in this one."""
        code = await asyncio.to_thread(program, list(arguments))
        return code, *capsys.readouterr()

    code, _, err = await run(at_the_desk)
    assert code == 0
    first, second = err.splitlines()[-2:]
    assert first.startswith("alice is signed in until ")
    assert second.startswith("bob is signed in until ")

    code, out, _ = await run(at_the_desk, "--headers", "alice")
    assert code == 0
    # The desk runs in this test, so what it logs is there too.
    headers = dict(line.split(": ", 1) for line in out.splitlines()[-2:])
    assert headers.keys() == {"Cookie", CSRF_HEADER}
    async with httpx2.AsyncClient(trust_env=False, headers=headers) as http:
        jobs = f"http://127.0.0.1:{site.api_port}/jobs"
        assert (await http.get(jobs)).json() == []
        started = await http.post(
            jobs, json={"loan_id": "tiny-loan"}, headers={"Idempotency-Key": "a key"}
        )
        assert started.json()["started_by"] == "alice"

    code, out, _ = await run(at_keycloak, "bob:desk-web", "loanbook")
    claims = claims_of(out.strip())
    assert claims["aud"] == RESOURCES["loanbook"]
    assert set(claims["scope"].split()) == {"loanbook:approve", "loanbook:read"}

    env.write_text(env.read_text().replace(PASSWORD, "wrong-FAKEFAKEFAKE"))
    assert (await run(at_keycloak, "bob:desk-web", "loanbook"))[0] == 1
    code, _, err = await run(at_the_desk, "bob")
    assert code == 1
    assert "Not signed in: bob didn't get past Keycloak" in err
    env.write_text("DESK_KEYCLOAK_PORT=9\nDESK_API_PORT=9\nDESK_DEMO_PASSWORD=x-FAKEFAKEFAKE\n")
    code, _, err = await run(at_keycloak, "bob:desk-web", "loanbook")
    assert code == 1
    assert "docker compose up --detach --wait keycloak" in err
    code, _, err = await run(at_the_desk, "bob")
    assert code == 1
    assert "docker compose up --detach --wait" in err
    assert "FAKEFAKEFAKE" not in err
