"""Signing in and out in a browser, and the ways round it that must not work.

Keycloak is a stand-in here. ``test_keycloak.py`` goes the same way with the real one.
"""

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
import pytest
from fastapi.routing import APIRoute
from pydantic import SecretStr

from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.runner import SdkAgentRunner
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.api import jobs as job_routes
from loan_desk.api import pages
from loan_desk.api.app import serve_api
from loan_desk.api.session import CSRF_FIELD, CSRF_HEADER, SESSION_COOKIE
from loan_desk.auth.oauth_apps import sign_ins_of
from loan_desk.db import open_engine
from loan_desk.mcp_client import McpJobBook
from loan_desk.settings import Settings
from tests.integration.agent_support import FAKE_KEY
from tests.integration.conftest import Desk
from tests.integration.job_support import open_job_desk
from tests.support import ALICE, TINY_LOAN_SCRIPT, ZOE, free_port
from tests.support.browser import Browser
from tests.support.desk_sign_in import headers_of, sign_in_at_the_desk
from tests.support.fake_keycloak import FakeKeycloak

pytestmark = pytest.mark.integration

PASSWORD = SecretStr("FAKEFAKEFAKE")


class Site:
    """The running desk, and as many browsers as a test wants."""

    def __init__(self, settings: Settings, desk: Desk, stack: AsyncExitStack) -> None:
        self.settings = settings
        self.desk = desk
        self._stack = stack

    async def browser(self, person: str | None = None) -> Browser:
        browser = await self._stack.enter_async_context(Browser.for_desk(self.settings))
        if person:
            await sign_in_at_the_desk(browser, self.settings, person, password=PASSWORD)
        return browser

    @asynccontextmanager
    async def with_other(self, **changes: object) -> AsyncGenerator["Site"]:
        """The same people and database, at a desk with other settings."""
        settings = self.settings.model_copy(update={"api_port": free_port(), **changes})
        async with serve_api(settings, settings.api_port):
            yield Site(settings, self.desk, self._stack)

    async def kept(self) -> dict[str, int]:
        """How many there are of each. The SDK also remembers for 20 minutes that a sign-in is done
        with, which isn't counted."""
        return {
            "sessions": await self.desk.count("desk.web_sessions"),
            "web tokens": await self.desk.count("desk.web_oauth_values WHERE store_key ~ 'tokens'"),
            "agent tokens": await self.desk.count(
                "desk.agent_oauth_values WHERE store_key ~ 'tokens'"
            ),
        }


@pytest.fixture
async def site(desk: Desk, servers: ServerUrls, keycloak: FakeKeycloak) -> AsyncGenerator[Site]:
    settings = desk.settings.model_copy(
        update={"api_port": free_port(), "filings_url": servers.filings}
    )
    async with AsyncExitStack() as stack:
        site = Site(settings, desk, stack)
        async with serve_api(settings, settings.api_port) as address:
            assert settings.desk_url == address.replace("127.0.0.1", "desk.localhost")
            yield site


# --- What the phase is for --------------------------------------------------------------


async def test_alice_starts_a_job_in_the_browser_and_the_loan_book_records_her(
    site: Site, servers: ServerUrls, tmp_path: Path
) -> None:
    browser = await site.browser()
    await browser.open(site.settings.desk_url)
    assert browser.buttons() == []
    assert "Sign in" in browser.shows()
    await sign_in_at_the_desk(browser, site.settings, "alice", password=PASSWORD)
    assert "Signed in as Alice until" in browser.shows()
    assert " EST." in browser.shows() or " EDT." in browser.shows()
    await browser.press("Start", loan_id="tiny-loan")
    assert browser.address == f"{site.settings.desk_url}/"
    assert "tiny-loan : waits for a worker" in browser.shows()

    with ScriptedApi(ScriptedModel(read_script(TINY_LOAN_SCRIPT))) as api:
        async with open_job_desk(site.desk) as jobs:
            sign_ins = sign_ins_of(site.settings, "desk-agent", jobs.worker_engine).of
            model = ModelConnection(base_url=api.url, api_key=FAKE_KEY)
            jobs.agent = SdkAgentRunner(model, servers, sign_ins, working_folder=tmp_path / "agent")
            jobs.book = McpJobBook(servers.loan_book, sign_ins(ALICE))
            await jobs.work()

    await browser.open(site.settings.desk_url)
    assert "waits for an approver" in browser.shows()
    assert "Started by Alice" in browser.shows()
    assert "Filings done: 3 of 3" in browser.shows()
    rows = await site.desk.rows("SELECT DISTINCT proposed_by FROM loanbook.change_sets")
    assert [row["proposed_by"] for row in rows] == [ALICE.subject]
    logged = await site.desk.rows(
        "SELECT DISTINCT actor_sub, client_id FROM audit.events "
        "WHERE server = 'loanbook' AND client_id <> 'desk-cli'"
    )
    assert [tuple(row.values()) for row in logged] == [(ALICE.subject, "desk-agent")]


async def test_a_job_goes_on_when_its_person_signs_in_again(site: Site) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    await alice.press("Sign out")
    async with open_job_desk(site.desk) as jobs:
        jobs.agent = _NeedsTheSignIn(
            sign_ins_of(site.settings, "desk-agent", jobs.worker_engine).of
        )
        await jobs.work()
    bob = await site.browser("bob")
    assert "waits for Alice to sign in again. Then it goes on by itself" in bob.shows()
    assert "Resume" not in bob.buttons()
    assert "Cancel" not in bob.buttons()
    await sign_in_at_the_desk(alice, site.settings, "alice", password=PASSWORD)
    assert "waits for a worker" in alice.shows()


class _NeedsTheSignIn:
    def __init__(self, sign_ins) -> None:
        self._sign_ins = sign_ins

    async def work_on(self, task, *_: object, **__: object) -> str:
        await self._sign_ins(task.run.actor).token("loanbook")
        raise AssertionError("There is a sign-in after all.")


# --- Who can do what --------------------------------------------------------------------


async def test_an_approver_can_sign_in_but_not_have_the_agent_work(site: Site) -> None:
    bob = await site.browser("bob")
    assert "Bob can't have the agent work: that needs the role analyst" in bob.shows()
    assert bob.buttons() == ["Sign out"]
    assert await site.kept() == {
        "sessions": 1,
        "web tokens": 1,
        "agent tokens": 0,
    }
    refused = await _post(bob, site, "/start-job", loan_id="tiny-loan", key=str(uuid4()))
    assert refused == 403
    assert await site.desk.count("desk.jobs") == 0


async def test_two_people_never_get_each_others_tokens(site: Site) -> None:
    browsers = await asyncio.gather(site.browser("alice"), site.browser("zoe"))
    async with open_engine(site.settings, "desk_api") as engine:
        agent = sign_ins_of(site.settings, "desk-agent", engine)
        for person in (ALICE, ZOE):
            for _ in range(3):
                for server in ("filings", "loanbook"):
                    token = await agent.of(person).token(server)
                    assert token.actor.subject == person.subject
        # Somebody who can write to the table swaps the two. They still don't get in.
        async with site.desk.owner.begin() as conn:
            await conn.exec_driver_sql(
                "UPDATE desk.agent_oauth_values a SET value = b.value "
                "FROM desk.agent_oauth_values b WHERE a.store_key <> b.store_key"
            )
        for person in (ALICE, ZOE):
            assert (
                await agent.app.auth(
                    "http://loanbook-mcp:8102/mcp", user_id=person.subject
                ).get_tokens()
                is None
            )
    for browser, name in zip(browsers, ("Alice", "Zoe"), strict=True):
        await browser.open(site.settings.desk_url)
        assert f"Signed in as {name}" in browser.shows()


async def test_nobody_can_touch_somebody_elses_job(site: Site) -> None:
    alice, zoe = await site.browser("alice"), await site.browser("zoe")
    await alice.press("Start")
    (row,) = await site.desk.rows("SELECT job_id FROM desk.jobs")
    job = str(row["job_id"])
    assert zoe.buttons() == ["Sign out", "Start"]
    await zoe.open(site.settings.desk_url)
    assert "Cancel" not in zoe.buttons()
    for path in ("/cancel-job", "/resume-job"):
        assert await _post(zoe, site, path, job_id=job) == 403
    (row,) = await site.desk.rows("SELECT state, started_by FROM desk.jobs")
    assert tuple(row.values()) == ("queued", ALICE.subject)
    await alice.open(site.settings.desk_url)
    await alice.press("Cancel")
    assert "tiny-loan : cancelled" in alice.shows()


# --- Ways round it ----------------------------------------------------------------------


def _routes(*methods: str) -> Iterator[tuple[str, str]]:
    some_id = str(uuid4())
    for router in (pages.router, job_routes.router):
        for route in router.routes:
            assert isinstance(route, APIRoute)
            for method in (route.methods or set()) & set(methods):
                yield method, route.path.replace("{job_id}", some_id).replace("{issuer_hash}", "x")


FOR_ANYBODY = {"/", "/sign-in", "/oauth/callback"}


async def test_everything_but_the_way_in_needs_a_sign_in(site: Site) -> None:
    routes = {(m, p) for m, p in _routes("GET", "POST") if p not in FOR_ANYBODY}
    assert len(routes) >= 12
    alice = await site.browser("alice")
    cookie = alice.cookie(SESSION_COOKIE)
    assert cookie is not None
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE desk.web_sessions SET expires_at = now()")
    for method, path in sorted(routes):
        for sent in (None, "made-up", cookie):  # Alice's has ended
            headers = {"Cookie": f"{SESSION_COOKIE}={sent}"} if sent else {}
            assert await _ask(site, method, path, headers) == 401, (method, path, sent)
    await alice.open(site.settings.desk_url)
    assert "Signed in" not in alice.shows()


async def test_the_cookie_alone_changes_nothing(site: Site) -> None:
    """A browser sends it along with whatever another page on this computer comes up with."""
    alice = await site.browser("alice")
    good = headers_of(alice)
    cookie = {"Cookie": good["Cookie"]}
    bob = headers_of(await site.browser("bob"))
    changing = set(_routes("POST"))
    assert len(changing) == 8
    own = {"Origin": site.settings.desk_url}
    for method, path in sorted(changing):
        for headers in (
            cookie,
            cookie | own,
            {**cookie, CSRF_HEADER: ""},
            {**cookie, CSRF_HEADER: "made-up"},
            {**cookie, CSRF_HEADER: bob[CSRF_HEADER]},
            good | {"Origin": "http://evil.example"},
            good | {"Origin": "http://localhost:9999"},
            good | {"Origin": "null"},
            good | {"Origin": site.settings.desk_url + "0"},
        ):
            assert await _ask(site, method, path, headers) == 403, (path, headers)
    # And nothing of it happened.
    await alice.open(site.settings.desk_url)
    assert "Signed in as Alice" in alice.shows()
    assert await site.desk.count("desk.jobs") == 0


async def test_a_form_on_another_site_doesnt_get_anywhere(site: Site) -> None:
    alice = await site.browser("alice")
    alice.address = "http://desk.localhost.evil.example/"  # where the browser says it was
    assert await _post(alice, site, "/start-job", loan_id="tiny-loan", key=str(uuid4())) == 403


async def test_a_cookie_that_somebody_planted_isnt_the_one_after_the_sign_in(site: Site) -> None:
    browser = await site.browser()
    planted = "planted-by-somebody"
    browser.cookies["desk.localhost", "/", SESSION_COOKIE] = planted
    await sign_in_at_the_desk(browser, site.settings, "alice", password=PASSWORD)
    now = browser.cookie(SESSION_COOKIE)
    assert now not in (None, planted)
    assert await _ask(site, "GET", "/jobs", {"Cookie": f"{SESSION_COOKIE}={planted}"}) == 401

    # The same when it is a real one, of somebody who signed in and then left the browser to her.
    zoe = await site.browser("zoe")
    planted = zoe.cookie(SESSION_COOKIE)
    assert planted is not None
    victim = await site.browser()
    victim.cookies["desk.localhost", "/", SESSION_COOKIE] = planted
    await victim.open(f"{site.settings.desk_url}/sign-in")
    await victim.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    assert "Signed in as Alice" in victim.shows()
    assert victim.cookie(SESSION_COOKIE) != planted
    assert await _ask(site, "GET", "/jobs", {"Cookie": f"{SESSION_COOKIE}={planted}"}) == 401


async def test_the_answer_to_somebody_elses_sign_in_is_refused(
    site: Site, keycloak: FakeKeycloak
) -> None:
    """Zoe stops halfway and has Alice's browser open the rest. Alice would then work as Zoe."""
    zoe = await site.browser()
    await zoe.open(f"{site.settings.desk_url}/sign-in")
    await zoe.press("Sign In", username="zoe", password="FAKEFAKEFAKE")
    first, for_loan_book = zoe.went[1], zoe.went[3]
    assert "/oauth/callback?" in first
    assert "/callback?" in for_loan_book

    nobody = await site.browser()
    alice = await site.browser("alice")
    before = alice.cookie(SESSION_COOKIE)
    for browser in (nobody, alice):
        await browser.open(first)
        assert browser.page.status_code == 400
        assert "You aren't signed in." in browser.shows()
    assert nobody.cookie(SESSION_COOKIE) is None
    assert alice.cookie(SESSION_COOKIE) == before
    # Nor in the steps for the agent, where Keycloak has already said yes.
    await nobody.open(for_loan_book)
    assert nobody.page.status_code == 401
    await alice.open(for_loan_book)
    assert alice.page.status_code == 400
    assert "The agent can't work for you until you sign in again." in alice.shows()
    async with open_engine(site.settings, "desk_api") as engine:
        token = await sign_ins_of(site.settings, "desk-agent", engine).of(ALICE).token("loanbook")
    assert token.actor.subject == ALICE.subject


async def test_an_answer_works_only_once(site: Site, keycloak: FakeKeycloak) -> None:
    alice = await site.browser()
    await alice.open(f"{site.settings.desk_url}/sign-in")
    await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    back = [address for address in alice.went if "/callback?" in address]
    assert len(back) == 3
    asked = keycloak.asked.count("token")
    first, *others = back
    await alice.open(first)
    assert alice.page.status_code == 400
    # Somebody may have pressed Reload in one of the agent's steps. That repeats nothing.
    for address in others:
        await alice.open(address)
        assert "Signed in as Alice" in alice.shows()
    await alice.press("Sign out")
    for address in others:
        await alice.open(address)
        assert alice.page.status_code == 401
    assert keycloak.asked.count("token") == asked + 1  # going on from the second step to the third


async def test_every_answer_for_the_agent_is_checked_too(site: Site) -> None:
    """These two steps are the SDK's. They have to be as strict as our own."""
    changes = ({"state": "another"}, {"state": ""}, {"iss": "http://evil.example/realms/desk"})
    for change in (*changes, {"iss": ""}, {"code": "made-up"}, {"error": "access_denied"}):
        alice = await site.browser("alice")
        address = await _stop_before_the_agents_answer(alice, site)
        parts = urlsplit(address)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()} | change
        changed = "&".join(f"{name}={value}" for name, value in query.items() if value)
        await alice.open(parts._replace(query=changed).geturl())
        assert alice.page.status_code == 400, change


async def _stop_before_the_agents_answer(browser: Browser, site: Site) -> str:
    """The address of Keycloak's next answer, which the browser hasn't opened yet."""
    await browser.press("Sign out")
    await browser.open(f"{site.settings.desk_url}/sign-in")

    class Stopped(Exception):
        pass

    ask = browser._request

    async def stop_there(method: str, address: str, *rest: object) -> object:
        if "/callback?" in address and "/oauth/callback?" not in address:
            raise Stopped(address)
        return await ask(method, address, *rest)  # ty: ignore[invalid-argument-type]

    browser._request = stop_there  # ty: ignore[invalid-assignment]
    with pytest.raises(Stopped) as stopped:
        await browser.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    browser._request = ask
    return str(stopped.value)


async def test_keycloak_answering_for_somebody_else_gives_the_agent_nothing(
    site: Site, keycloak: FakeKeycloak
) -> None:
    """In another tab, Zoe signs in at Keycloak between Alice's first step and the agent's."""
    alice = await site.browser()
    await alice.open(f"{site.settings.desk_url}/sign-in")
    real = keycloak._auth

    def as_zoe(query: dict[str, str], cookie: str | None) -> tuple[int, dict[str, str], bytes]:
        if query["client_id"] == "desk-agent":
            cookie = keycloak.remember("zoe").id
        return real(query, cookie)

    keycloak._auth = as_zoe
    try:
        await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    finally:
        keycloak._auth = real
    assert alice.page.status_code == 400
    assert "You are signed in here as Alice, and at Keycloak as somebody else." in alice.shows()
    assert "Start" not in alice.buttons()
    assert (await site.kept())["agent tokens"] == 0


async def test_no_address_leads_away_from_the_desk(site: Site, keycloak: FakeKeycloak) -> None:
    ours = {site.settings.desk_url, keycloak.issuer.removesuffix("/realms/desk")}
    evil = "http://evil.example/"
    alice = await site.browser("alice")
    cookies = {None: {}, "alice": {"Cookie": headers_of(alice)["Cookie"]}}
    for who, headers in cookies.items():
        for path in (
            f"/sign-in?next={evil}&redirect_uri={evil}&return_to={evil}",
            f"/oauth/callback?next={evil}&redirect_uri={evil}",
            f"/oauth/x/callback?next={evil}&iss={evil}",
            "//evil.example",
            "//evil.example/sign-in",
            "/%2F%2Fevil.example",
            "/sign-in/",
            "/jobs/",
            "/docs/../..//evil.example",
        ):
            for host in (urlsplit(site.settings.desk_url).netloc, "127.0.0.1"):
                answer = await _send(site, "GET", path, {**headers, "Host": host})
                where = answer.headers.get("location")
                if where is None:
                    continue
                to = urlsplit(where)
                assert not where.startswith("//"), (who, path, where)
                assert "evil" not in to.netloc, (who, path, where)
                if to.netloc and to.hostname != "127.0.0.1":
                    assert f"{to.scheme}://{to.netloc}" in ours, (who, path, where)
                    asked = parse_qs(to.query).get("redirect_uri", [site.settings.desk_url])
                    assert asked[0].startswith(site.settings.desk_url)
    refused = await _send(site, "GET", "/", {"Host": "evil.example"})
    assert refused.status_code == 400


# --- What the browser is told -----------------------------------------------------------


async def test_the_cookies_and_the_page_give_little_away(site: Site) -> None:
    browser = await site.browser()
    await browser.open(f"{site.settings.desk_url}/sign-in")
    begun = await _send(site, "GET", "/sign-in", {})
    (line,) = begun.headers.get_list("set-cookie")
    assert "HttpOnly" in line
    assert "SameSite=lax" in line
    assert "Path=/oauth" in line
    await browser.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    assert browser.cookie("desk_sign_in") is None  # done with
    page = browser.page
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy
    assert "unsafe" not in policy
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "same-origin"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "<script" not in page.text
    cookie = browser.cookie(SESSION_COOKIE)
    assert cookie is not None
    assert cookie not in page.text
    assert "eyJ" not in page.text


async def test_a_name_is_only_text(site: Site, keycloak: FakeKeycloak) -> None:
    name = '<script>alert("x")</script>'
    keycloak.people["mallory"] = ("id-of-mallory", name, {"analyst"})
    mallory = await site.browser("mallory")
    await mallory.press("Start")
    zoe = await site.browser("zoe")
    for browser in (mallory, zoe):
        await browser.open(site.settings.desk_url)
        assert name in browser.shows()
        assert "<script" not in browser.page.text


async def test_people_sign_in_at_one_address_and_scripts_from_elsewhere_run_at_another(
    site: Site,
) -> None:
    port = site.settings.api_port
    plain = {"Host": f"127.0.0.1:{port}"}
    desk = {"Host": f"desk.localhost:{port}"}
    documentation = await _send(site, "GET", "/docs", plain)
    assert documentation.status_code == 200
    assert "<script" in documentation.text
    away = await _send(site, "GET", "/docs", desk)
    assert away.headers["location"] == f"http://127.0.0.1:{port}/docs"
    for path in ("/", "/sign-in", "/oauth/callback?code=x&state=x"):
        moved = await _send(site, "GET", path, plain)
        assert (moved.status_code, moved.headers["location"]) == (303, site.settings.desk_url)
        assert "set-cookie" not in moved.headers
    for headers in (plain, desk):
        assert (await _send(site, "GET", "/healthz", headers)).json() == {"status": "ok"}


# --- What is kept, and what happens when it goes ----------------------------------------


async def test_nothing_in_the_database_can_be_used_by_whoever_reads_it(
    site: Site, keycloak: FakeKeycloak, caplog: pytest.LogCaptureFixture, capsys
) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    cookie, token = headers_of(alice).values()
    secrets = [cookie.partition("=")[2], token, *keycloak.grants, *keycloak.codes, "eyJ"]
    assert len(secrets) == 6
    names = await site.desk.rows(
        "SELECT schemaname || '.' || relname AS name FROM pg_stat_user_tables"
    )
    assert "desk.web_oauth_values" in [row["name"] for row in names]
    for row in names:
        for kept in await site.desk.rows(f"SELECT t::text AS all FROM {row['name']} t"):
            for secret in secrets:
                assert secret not in kept["all"], row["name"]
                assert secret.encode().hex() not in kept["all"], row["name"]
    assert await site.kept() == {
        "sessions": 1,
        "web tokens": 1,
        "agent tokens": 2,
    }
    said = caplog.text + "".join(capsys.readouterr())
    assert "signed_in" in said
    for secret in secrets:
        assert secret not in said


async def test_signing_out_ends_it_everywhere(site: Site, keycloak: FakeKeycloak) -> None:
    alice = await site.browser("alice")
    old = headers_of(alice)
    await alice.press("Sign out")
    assert "You are signed out." in alice.shows()
    assert alice.cookie(SESSION_COOKIE) is None
    assert await _ask(site, "GET", "/jobs", old) == 401
    assert keycloak.sign_ins == {}
    assert set((await site.kept()).values()) == {0}
    await alice.open(f"{site.settings.desk_url}/sign-in")
    assert alice.address.startswith(keycloak.issuer)  # and there it asks for the password


async def test_signing_out_in_one_browser_leaves_the_other_alone(site: Site) -> None:
    old, new = await site.browser("alice"), await site.browser("alice")
    await old.press("Sign out")
    await new.open(site.settings.desk_url)
    assert "Signed in as Alice" in new.shows()
    assert "Start" in new.buttons()  # the agent works with the newer sign-in
    await new.press("Sign out")
    assert (await site.kept())["agent tokens"] == 0


async def test_signing_out_while_keycloak_is_away(site: Site) -> None:
    alice = await site.browser("alice")
    old = headers_of(alice)
    async with site.with_other(keycloak_host="127.0.0.2") as away:
        answer = await _send(away, "POST", "/sign-out", old)
        assert answer.status_code == 200
        assert "Keycloak couldn&#39;t be told" in answer.text
        assert await _ask(away, "GET", "/jobs", old) == 401
    assert await _ask(site, "GET", "/jobs", old) == 401
    assert (await site.kept())["agent tokens"] == 0


@pytest.mark.parametrize("name", ["agent_tokens_key", "web_tokens_key"])
async def test_a_lost_key_means_signing_in_again_and_nothing_worse(site: Site, name: str) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    cookie = headers_of(alice)["Cookie"].partition("=")[2]
    new_key = SecretStr("a-new-key-FAKEFAKEFAKE-of-32-characters")
    async with site.with_other(**{name: new_key}) as other:
        browser = await other.browser()
        browser.cookies["desk.localhost", "/", SESSION_COOKIE] = cookie
        await browser.open(other.settings.desk_url)
        if name == "web_tokens_key":
            assert "Signed in" not in browser.shows()
            await browser.follow("Sign in")
        else:
            assert "The agent can't work for you now." in browser.shows()
            assert "Start" not in browser.buttons()
            await browser.press("Sign in again")
        await browser.press("Sign In", username="alice", password="FAKEFAKEFAKE")
        assert "Signed in as Alice" in browser.shows()
        assert "Start" in browser.buttons()
        assert "Cancel" in browser.buttons()  # her job is still there, and hers


async def test_a_sign_in_that_is_nearly_over_is_asked_for_again(
    site: Site, keycloak: FakeKeycloak
) -> None:
    """Keycloak lets her in without a password, but only for what is left of her eight hours."""
    keycloak.sign_in_seconds = 20 * 60
    alice = await site.browser()
    await alice.open(f"{site.settings.desk_url}/sign-in")
    await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    assert alice.address.startswith(keycloak.issuer)  # it asks for the password once more
    await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    assert "The sign-in of Alice is almost over" in alice.shows()  # that didn't help, so it ends
    assert "Start" not in alice.buttons()
    keycloak.sign_in_seconds = 28800
    alice.cookies.pop(("desk.localhost", "/", SESSION_COOKIE))
    await alice.open(f"{site.settings.desk_url}/sign-in")
    assert alice.address.startswith(keycloak.issuer)  # it asks for the password this time
    await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    assert "Start" in alice.buttons()


async def test_a_session_ends_when_keycloak_no_longer_stands_by_it(
    site: Site, keycloak: FakeKeycloak
) -> None:
    """Somebody ended it there, or removed her. The desk hears of it when it renews the token."""
    keycloak.token_seconds = 1
    alice = await site.browser("alice")
    headers = headers_of(alice)
    assert await _ask(site, "GET", "/jobs", headers) == 200  # renewed
    async with site.with_other(keycloak_host="127.0.0.2") as away:
        assert await _ask(away, "GET", "/jobs", headers) == 200  # it can't be asked, so she stays
    keycloak.has_ended = True
    await asyncio.sleep(1)  # the token that was just renewed runs out
    answers = await asyncio.gather(*(_ask(site, "GET", "/jobs", headers) for _ in range(4)))
    assert set(answers) == {401}
    await alice.open(site.settings.desk_url)
    assert "Signed in" not in alice.shows()
    assert set((await site.kept()).values()) == {0}


async def test_signing_in_again_in_the_same_browser(site: Site, keycloak: FakeKeycloak) -> None:
    """Keycloak goes on with the sign-in that it has. Only the desk's session is a new one."""
    alice = await site.browser("alice")
    before = alice.cookie(SESSION_COOKIE)
    await alice.open(f"{site.settings.desk_url}/sign-in")
    assert "Start" in alice.buttons()
    assert alice.cookie(SESSION_COOKIE) != before
    assert len(keycloak.sign_ins) == 1
    assert await site.kept() == {"sessions": 1, "web tokens": 1, "agent tokens": 2}


async def test_keycloak_going_away_in_the_middle_isnt_a_refusal(
    site: Site, keycloak: FakeKeycloak
) -> None:
    alice = await site.browser()
    await alice.open(f"{site.settings.desk_url}/sign-in")
    real = keycloak._token

    def not_for_the_agent(client_id: str, form: dict[str, str]) -> tuple[int, dict[str, object]]:
        return (503, {}) if client_id == "desk-agent" else real(client_id, form)

    keycloak._token = not_for_the_agent
    try:
        await alice.press("Sign In", username="alice", password="FAKEFAKEFAKE")
    finally:
        keycloak._token = real
    assert alice.page.status_code == 503
    assert "Keycloak doesn't answer now." in alice.shows()
    assert "Sign in again" in alice.buttons()


async def test_a_job_of_somebody_who_lost_the_role_says_what_it_needs(
    site: Site, keycloak: FakeKeycloak
) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    await alice.press("Sign out")
    async with open_job_desk(site.desk) as jobs:
        sign_ins = sign_ins_of(site.settings, "desk-agent", jobs.worker_engine).of
        jobs.agent = _NeedsTheSignIn(sign_ins)
        await jobs.work()
    subject, name, _ = keycloak.people["alice"]
    keycloak.people["alice"] = (subject, name, set())
    await sign_in_at_the_desk(alice, site.settings, "alice", password=PASSWORD)
    assert "waits for you to sign in with the role analyst" in alice.shows()
    await alice.press("Cancel")
    assert "tiny-loan : cancelled" in alice.shows()


async def test_a_role_that_was_taken_away_counts_from_the_next_sign_in(
    site: Site, keycloak: FakeKeycloak
) -> None:
    alice = await site.browser("alice")
    subject, name, _ = keycloak.people["alice"]
    keycloak.people["alice"] = (subject, name, set())
    await alice.press("Sign out")
    await sign_in_at_the_desk(alice, site.settings, "alice", password=PASSWORD)
    assert "that needs the role analyst" in alice.shows()
    assert (await site.kept())["agent tokens"] == 0


async def test_old_sessions_are_cleared_away_at_the_next_sign_in(site: Site) -> None:
    await site.browser("alice")
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE desk.web_sessions SET expires_at = now()")
    await site.browser("bob")
    kept = await site.kept()
    assert (kept["sessions"], kept["web tokens"]) == (1, 1)


async def test_a_wrong_loan_is_explained_on_the_page(site: Site) -> None:
    alice = await site.browser("alice")
    for loan, status, why in (
        ("no-such-loan", 404, "There are no filings for no-such-loan."),
        ("<b>", 422, "A loan's id has only small letters"),
    ):
        await alice.open(site.settings.desk_url)
        await alice.press("Start", loan_id=loan)
        assert alice.page.status_code == status
        assert why in alice.shows()
    await alice.open(site.settings.desk_url)
    await alice.press("Start")
    await alice.press("Start")
    assert alice.page.status_code == 409
    assert "There is already a job for tiny-loan" in alice.shows()


# --- Helpers ----------------------------------------------------------------------------


async def _send(site: Site, method: str, path: str, headers: dict[str, str]):
    port = site.settings.api_port
    async with httpx2.AsyncClient(trust_env=False) as http:
        return await http.request(
            method,
            f"http://127.0.0.1:{port}{path}",
            headers={"Host": f"desk.localhost:{port}", **headers},
        )


async def _ask(site: Site, method: str, path: str, headers: dict[str, str]) -> int:
    return (await _send(site, method, path, headers)).status_code


async def _post(browser: Browser, site: Site, path: str, **fields: str) -> int:
    """A form that isn't on the page, but with what the page has: the token and the cookie."""
    token = headers_of(browser)[CSRF_HEADER]
    answer = await browser._go(
        "POST", f"{site.settings.desk_url}{path}", {CSRF_FIELD: token, **fields}, None
    )
    return answer.status_code
