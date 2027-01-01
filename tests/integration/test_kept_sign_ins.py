"""Sign-ins in Postgres, and what happens when several programs use one at the same time."""

import asyncio
import datetime as dt
from typing import Any
from uuid import UUID

import pytest
from mcp.client.oauth import InMemoryOAuthStore
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.auth.oauth_apps import AGENT_TOKENS_LAST, sign_ins_of
from loan_desk.auth.oauth_store import PostgresOAuthStore
from loan_desk.auth.scopes import RESOURCES
from loan_desk.db import open_engine
from loan_desk.jobs.sign_ins import has_signed_in_since
from loan_desk.ports import SignInNeeded
from tests.contracts import check_oauth_store, check_token_source
from tests.integration.conftest import Desk
from tests.integration.job_support import open_job_desk
from tests.support import ALICE, DANA
from tests.support.fake_keycloak import FakeKeycloak
from tests.support.sign_ins import let_agent_work_for, let_in

pytestmark = pytest.mark.integration

KEY = SecretStr("a-key-FAKEFAKEFAKE-of-32-characters")


async def test_the_store_does_what_the_sdk_asks_of_one(desk: Desk) -> None:
    await check_oauth_store(InMemoryOAuthStore())
    async with open_engine(desk.settings, "desk_api") as engine:
        await check_oauth_store(PostgresOAuthStore(engine, "agent_oauth_values", KEY))
        await check_oauth_store(PostgresOAuthStore(engine, "web_oauth_values", KEY))


async def test_a_value_of_an_earlier_key_counts_as_not_there(desk: Desk) -> None:
    other = SecretStr("another-key-FAKEFAKEFAKE-32-characters")
    async with open_engine(desk.settings, "desk_api") as engine:
        before = PostgresOAuthStore(engine, "agent_oauth_values", other)
        await check_oauth_store(before)
        after = PostgresOAuthStore(engine, "agent_oauth_values", KEY)
        for row in await desk.rows("SELECT store_key FROM desk.agent_oauth_values"):
            assert await after.get(row["store_key"]) is None
            assert await after.compare_and_set(row["store_key"], None, "new", None)
            assert await after.get(row["store_key"]) == "new"


async def test_what_has_run_out_is_cleared_away(desk: Desk) -> None:
    await let_agent_work_for(desk.settings, "alice")
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO desk.agent_oauth_values (store_key, value, expires_at) "
            "VALUES ('old', '', now() - interval '1 second')"
        )
    async with open_engine(desk.settings, "desk_api") as engine:
        await PostgresOAuthStore(engine, "agent_oauth_values", KEY).forget_expired()
    keys = await desk.rows("SELECT store_key FROM desk.agent_oauth_values")
    assert len(keys) == 2
    assert "old" not in [row["store_key"] for row in keys]


async def test_a_kept_sign_in_is_a_token_source(desk: Desk) -> None:
    await let_agent_work_for(desk.settings, "alice")
    cookie, _ = await let_in(desk.settings, "dana")
    async with (
        open_engine(desk.settings, "desk_worker") as worker,
        open_engine(desk.settings, "desk_api") as api,
    ):
        await check_token_source(sign_ins_of(desk.settings, "desk-agent", worker).of(ALICE), ALICE)
        (session,) = await desk.rows("SELECT session_key FROM desk.web_sessions")
        web = sign_ins_of(desk.settings, "desk-web", api, account=session["session_key"])
        assert (await web.of(DANA).token("loanbook")).actor == DANA
        elsewhere = sign_ins_of(desk.settings, "desk-web", api, account=cookie)
        with pytest.raises(SignInNeeded, match="Dana isn't signed in for desk-web"):
            await elsewhere.of(DANA).token("loanbook")


async def test_two_workers_that_renew_a_sign_in_at_once_leave_one_good_token(
    desk: Desk, keycloak: FakeKeycloak
) -> None:
    keycloak.token_seconds = 60  # so each of them finds that it needs a new one
    await let_agent_work_for(desk.settings, "alice")
    keycloak.token_seconds = 1800
    keycloak.refreshes_wait = 0.5
    keycloak.asked.clear()
    async with (
        open_engine(desk.settings, "desk_worker") as one,
        open_engine(desk.settings, "desk_worker") as other,
    ):
        sources = [
            sign_ins_of(desk.settings, "desk-agent", engine).of(ALICE)
            for engine in (one, other, one, other)
        ]
        tokens = await asyncio.gather(
            *(source.token("loanbook", good_for=AGENT_TOKENS_LAST) for source in sources)
        )
        assert keycloak.asked.count("token") == 1
        assert len({token.value.get_secret_value() for token in tokens}) == 1
        # What is kept is that one, and it can be renewed again.
        app = sign_ins_of(desk.settings, "desk-agent", other).app
        kept = await app.auth(RESOURCES["loanbook"], user_id=ALICE.subject).get_tokens()
        assert kept is not None
        assert kept.access_token == tokens[0].value.get_secret_value()
        sources[0].drop("loanbook", tokens[0])
        assert (await sources[0].token("loanbook")).value != tokens[0].value


async def test_a_sign_in_during_the_very_end_of_a_run_is_never_missed(desk: Desk) -> None:
    """The worker finds that the sign-in has ended, and is about to say so. In that moment the
    person signs in again. Whoever is first, the job has to go on."""
    async with open_job_desk(desk) as jobs:
        said_no, may_go_on = asyncio.Event(), asyncio.Event()

        class SignInHasEnded:
            async def work_on(self, *_: object, **__: object) -> str:
                said_no.set()
                await may_go_on.wait()
                raise SignInNeeded("The sign-in of Alice has ended.")

        jobs.agent = SignInHasEnded()
        job = await jobs.started()
        job_id = UUID(job.removeprefix("/jobs/"))

        async def run_and_sign_in(seconds_between: float) -> list[str]:
            """What was noted in the job. Below zero, the sign-in is done first."""
            before = len(await jobs.kinds(job))
            said_no.clear()
            may_go_on.clear()
            run = asyncio.create_task(jobs.worker().run(job_id))
            await said_no.wait()
            if seconds_between < 0:
                await let_agent_work_for(desk.settings, "alice")
                may_go_on.set()
            else:
                may_go_on.set()
                await asyncio.sleep(seconds_between)
                await let_agent_work_for(desk.settings, "alice")
            await run
            assert (await jobs.get(job))["state"] == "queued"
            return [k for k in (await jobs.kinds(job))[before:] if k != "filing_started"]

        assert await run_and_sign_in(-1) == ["running", "queued"]
        assert await run_and_sign_in(0.5) == ["running", "waiting_for_person", "queued"]
        for milliseconds in range(0, 30, 3):  # and somewhere around the same moment
            await run_and_sign_in(milliseconds / 1000)
        # One entry in the queue from the start, and one more for each time.
        assert len(await jobs.queued()) == 13


async def test_a_sign_in_waits_for_a_worker_that_is_just_leaving_the_job(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker has looked for a new sign-in and seen none. The next moment there is one."""
    has_looked = asyncio.Event()

    async def look_and_dawdle(conn: AsyncConnection, *args: Any) -> bool:
        found = await has_signed_in_since(conn, *args)
        has_looked.set()
        await asyncio.sleep(1)
        return found

    monkeypatch.setattr("loan_desk.jobs.worker.has_signed_in_since", look_and_dawdle)
    async with open_job_desk(desk) as jobs:

        class SignInHasEnded:
            async def work_on(self, *_: object, **__: object) -> str:
                raise SignInNeeded("The sign-in of Alice has ended.")

        jobs.agent = SignInHasEnded()
        job = await jobs.started()
        run = asyncio.create_task(jobs.worker().run(UUID(job.removeprefix("/jobs/"))))
        await has_looked.wait()
        await let_agent_work_for(desk.settings, "alice")
        await run
        assert (await jobs.get(job))["state"] == "queued"


async def test_a_sign_in_from_before_a_run_doesnt_start_it_again_and_again(desk: Desk) -> None:
    await let_agent_work_for(desk.settings, "alice")
    async with open_job_desk(desk) as jobs:

        class SignInIsAlmostOver:
            runs = 0

            async def work_on(self, *_: object, **__: object) -> str:
                self.runs += 1
                raise SignInNeeded("The sign-in of Alice is almost over.")

        jobs.agent = agent = SignInIsAlmostOver()
        job = await jobs.started()
        await jobs.work()
        assert agent.runs == 1
        now = await jobs.get(job)
        assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["sign_in"])
        assert dt.datetime.fromisoformat(now["updated_at"]) > dt.datetime.fromisoformat(
            now["created_at"]
        )
