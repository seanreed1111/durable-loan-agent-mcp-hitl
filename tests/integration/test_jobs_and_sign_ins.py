"""A job works with the kept sign-in of the person who started it. This is the real agent loop."""

import asyncio
import datetime as dt
import json
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.runner import SdkAgentRunner
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.auth.oauth_apps import AGENT_TOKENS_LAST, sign_ins_of
from loan_desk.auth.scopes import ServerName
from loan_desk.auth.verifier import KeycloakUnreachable
from loan_desk.db import open_engine
from loan_desk.jobs.sign_ins import say_goodbye
from loan_desk.mcp_client import McpFilings, McpJobBook, ServerUnreachable, ToolCallFailed
from loan_desk.mcp_servers.serving import serve_filings
from loan_desk.ports import AgentRunner, FilingTask, SignInNeeded, Token, TokenSource
from tests.integration.agent_support import COMPACT_WINDOW, FAKE_KEY
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, LOAN, TINY_LOAN_SCRIPT, ZOE
from tests.support.fake_keycloak import FakeKeycloak, SigningKey
from tests.support.sign_ins import let_agent_work_for
from tests.support.tokens import SignedIn

pytestmark = pytest.mark.integration


@pytest.fixture
async def jobs(
    desk: Desk, servers: ServerUrls, keycloak: FakeKeycloak, tmp_path: Path
) -> AsyncGenerator[JobDesk]:
    """As ``desk worker`` puts it together, with Alice signed in for the agent."""
    await let_agent_work_for(desk.settings, "alice")
    with ScriptedApi(ScriptedModel(read_script(TINY_LOAN_SCRIPT))) as api:
        async with open_job_desk(desk) as job_desk:
            sign_ins = sign_ins_of(desk.settings, "desk-agent", job_desk.worker_engine).of
            model = ModelConnection(base_url=api.url, api_key=FAKE_KEY)
            job_desk.agent = SdkAgentRunner(
                model,
                servers,
                sign_ins,
                working_folder=tmp_path / "agent",
                compact_window=COMPACT_WINDOW,
            )
            job_desk.book = McpJobBook(servers.loan_book, sign_ins(ALICE))
            yield job_desk


async def test_the_loan_book_and_its_log_name_the_person_and_the_program(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    proposed = await jobs.desk.rows("SELECT DISTINCT proposed_by FROM loanbook.change_sets")
    assert [row["proposed_by"] for row in proposed] == [ALICE.subject]
    logged = await jobs.desk.rows(
        "SELECT DISTINCT actor_sub, client_id FROM audit.events "
        "WHERE client_id <> 'desk-cli'"  # which added the loan
    )
    assert [tuple(row.values()) for row in logged] == [(ALICE.subject, "desk-agent")]


async def test_no_token_is_kept_with_the_job(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    kept = [
        str(dict(row))
        for table in (
            "session_entries",
            "job_events",
            "jobs",
            "job_steps",
            "model_usage",
            "model_routes",
            "screenings",
        )
        for row in await jobs.desk.rows(f"SELECT * FROM desk.{table}")
    ]
    kept += [str(dict(row)) for row in await jobs.desk.rows("SELECT * FROM audit.events")]
    assert len(kept) > 20
    assert not [text for text in kept if "eyJ" in text or "Bearer" in text]
    assert "eyJ" not in json.dumps(await jobs.get(job))


async def _run_out(jobs: JobDesk) -> None:
    """What was kept for the agent is too old now, as after eight hours."""
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE desk.agent_oauth_values SET expires_at = now()")


async def test_a_job_whose_sign_in_has_ended_waits_and_goes_on_after_a_new_one(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    keycloak.token_seconds = 10 * 60  # so the agent needs a new token
    await let_agent_work_for(jobs.desk.settings, "alice")
    job = await jobs.started()
    keycloak.has_ended = True
    await jobs.work()
    waiting = await jobs.get(job)
    assert (waiting["state"], waiting["waiting_for"]) == ("waiting_for_person", ["sign_in"])
    assert waiting["problem"] == (
        f"The sign-in of Alice has ended. Sign in again at {jobs.desk.settings.desk_url}"
    )
    assert waiting["spend"]["replies"] == 0
    assert waiting["attempts"] == 0
    assert await jobs.proposals() == []
    assert await jobs.queued() == []  # nothing happens until she is back

    keycloak.reset()
    await let_agent_work_for(jobs.desk.settings, "bob")
    assert (await jobs.get(job))["state"] == "waiting_for_person"  # it isn't Bob's
    await let_agent_work_for(jobs.desk.settings, "alice")
    assert (await jobs.get(job))["state"] == "queued"  # without anybody pressing Resume
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    events = (await jobs.get(f"{job}/events"))["events"]
    assert [e["details"]["reason"] for e in events if "reason" in e["details"]] == [
        "signed in again"
    ]


async def test_a_sign_in_that_ends_between_two_filings_costs_nothing(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    """What is done stays done, and the filing it stopped at still has all its tries."""
    jobs.max_attempts = 1

    class EndsAfterTheFirst:
        def __init__(self, agent: AgentRunner) -> None:
            self.agent = agent
            self.filings: list[str] = []

        async def work_on(self, task: FilingTask, *args: Any, **options: Any) -> str:
            self.filings.append(task.filing.document_id)
            if len(self.filings) == 2:
                keycloak.token_seconds = 10 * 60
                keycloak.has_ended = True
                await _run_out(jobs)
            return await self.agent.work_on(task, *args, **options)

    jobs.agent = agent = EndsAfterTheFirst(jobs.agent)
    job = await jobs.started()
    await jobs.work()
    waiting = await jobs.get(job)
    assert waiting["waiting_for"] == ["sign_in"]
    assert [f["state"] for f in waiting["filings"]] == [
        "submitted",
        "not_started",
        "not_started",
    ]

    keycloak.reset()
    await let_agent_work_for(jobs.desk.settings, "alice")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert agent.filings == ["credit-agreement", "amendment-1", "amendment-1", "amendment-2"]


@pytest.mark.parametrize("minutes", [20, 22])
async def test_no_filing_is_started_that_the_sign_in_wont_outlast(
    jobs: JobDesk, keycloak: FakeKeycloak, minutes: int
) -> None:
    """Claude Code can't renew its token, and a filing may take 20 minutes."""
    keycloak.sign_in_seconds = minutes * 60
    await let_agent_work_for(jobs.desk.settings, "alice")
    job = await jobs.started()
    await jobs.work()
    left = await jobs.get(job)
    if minutes == 22:
        assert left["waiting_for"] == ["approval"]
        return
    assert left["waiting_for"] == ["sign_in"]
    assert "The sign-in of Alice is almost over." in left["problem"]
    assert left["spend"]["replies"] == 0


async def test_somebody_who_isnt_an_analyst_cant_have_the_agent_work(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    """To sign in again wouldn't help, so the job doesn't wait for that."""
    subject, name, _ = keycloak.people["alice"]
    keycloak.people["alice"] = (subject, name, {"approver"})
    await let_agent_work_for(jobs.desk.settings, "alice")
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert "Alice can't have loanbook:propose: that needs the role analyst" in failed["problem"]


async def test_a_keycloak_that_is_away_isnt_a_sign_in_that_has_ended(
    jobs: JobDesk, servers: ServerUrls, keycloak: FakeKeycloak, tmp_path: Path
) -> None:
    keycloak.token_seconds = 10 * 60  # so the agent needs a new token
    await let_agent_work_for(jobs.desk.settings, "alice")
    away = jobs.desk.settings.model_copy(update={"keycloak_host": "127.0.0.2"})
    source = sign_ins_of(away, "desk-agent", jobs.worker_engine).of(ALICE)
    with pytest.raises(KeycloakUnreachable, match="Keycloak doesn't answer now"):
        await source.token("loanbook", good_for=AGENT_TOKENS_LAST)
    model = ModelConnection(base_url="http://127.0.0.1:9", api_key=FAKE_KEY)
    jobs.agent = SdkAgentRunner(
        model, servers, lambda _: source, working_folder=tmp_path, compact_window=COMPACT_WINDOW
    )
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert "Keycloak doesn't answer now" in failed["problem"]


async def test_a_cancelled_job_takes_its_proposals_back_after_the_next_sign_in(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    job = await jobs.started()
    await jobs.work()
    await _run_out(jobs)
    keycloak.has_ended = True
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    assert (await jobs.get(job))["state"] == "cancelled"
    assert await jobs.proposals() == ["pending"] * 3  # the queue tries again, for half an hour
    *_, last = (await jobs.get(f"{job}/events"))["events"]
    assert last["kind"] == "proposals_still_open"
    assert "Sign in again at http://desk.localhost" in last["details"]["problem"]
    with pytest.raises(SignInNeeded):  # the second try
        await jobs.worker().withdraw(UUID(job.removeprefix("/jobs/")))
    assert (await jobs.kinds(job)).count("proposals_still_open") == 1

    keycloak.reset()
    await let_agent_work_for(jobs.desk.settings, "alice")
    await jobs.work()
    assert await jobs.proposals() == ["withdrawn"] * 3
    assert (await jobs.get(job))["state"] == "cancelled"


async def test_proposals_that_were_only_partly_taken_back_arent_forgotten(
    jobs: JobDesk, keycloak: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sign-in ends between the first and the second. Then the queue gives up."""
    job = await jobs.started()
    await jobs.work()
    real = jobs.book.withdraw_change_set

    async def ends_after_the_first(*args: Any, **options: Any) -> None:
        await real(*args, **options)
        keycloak.has_ended = True
        await _run_out(jobs)

    monkeypatch.setattr(jobs.book, "withdraw_change_set", ends_after_the_first)
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    assert sorted(await jobs.proposals()) == ["pending", "pending", "withdrawn"]
    assert (await jobs.kinds(job))[-2:] == ["proposals_withdrawn", "proposals_still_open"]
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL search_path = desk")
        await conn.exec_driver_sql(
            "UPDATE procrastinate_jobs SET status = 'failed' WHERE status = 'todo'"
        )
    monkeypatch.undo()
    keycloak.reset()
    await let_agent_work_for(jobs.desk.settings, "alice")
    await jobs.work()
    assert await jobs.proposals() == ["withdrawn"] * 3


async def test_signing_out_stops_an_agent_that_is_at_work(jobs: JobDesk) -> None:
    """Its tokens would be good for another half hour, and the servers don't ask Keycloak."""
    at_work = asyncio.Event()
    was_stopped = asyncio.Event()

    class NeverDone:
        async def work_on(self, *_: Any, **__: Any) -> str:
            at_work.set()
            try:
                await asyncio.sleep(60)
            finally:
                was_stopped.set()
            return "done"

    jobs.agent, real = NeverDone(), jobs.agent
    job = await jobs.started()
    async with jobs.working():
        await asyncio.wait_for(at_work.wait(), 20)
        async with open_engine(jobs.desk.settings, "desk_api") as engine:
            await say_goodbye(engine, ALICE.subject)
        await asyncio.wait_for(was_stopped.wait(), 5)
        waiting = await jobs.until(job, "waiting_for_person")
    assert waiting["waiting_for"] == ["sign_in"]
    assert waiting["problem"] == "Alice has signed out."
    jobs.agent = real
    await let_agent_work_for(jobs.desk.settings, "alice")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


async def test_nobody_works_on_a_job_with_somebody_elses_sign_in(
    jobs: JobDesk, servers: ServerUrls, tmp_path: Path
) -> None:
    book = McpJobBook(servers.loan_book, SignedIn(ZOE))
    with pytest.raises(SignInNeeded, match="This sign-in is of Zoe, not of Alice"):
        await book.start_run(ALICE, uuid4(), LOAN, 1)

    model = ModelConnection(base_url="http://127.0.0.1:9", api_key=FAKE_KEY)
    jobs.agent = SdkAgentRunner(
        model,
        servers,
        lambda _: SignedIn(ZOE),
        working_folder=tmp_path / "agent",
        compact_window=COMPACT_WINDOW,
    )
    job = await jobs.started()
    await jobs.work()
    assert "isn't of the person whose job this is" in (await jobs.get(job))["problem"]


async def test_a_token_that_a_server_refuses_is_replaced(
    desk: Desk, keycloak: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keycloak has a new key since, and the server has already seen it."""
    monkeypatch.setattr("loan_desk.auth.verifier._LOOKS_AGAIN_AFTER", dt.timedelta(0))
    await let_agent_work_for(desk.settings, "alice")
    async with open_engine(desk.settings, "desk_worker") as engine:
        await _keeps_working(
            sign_ins_of(desk.settings, "desk-agent", engine).of(ALICE), desk, keycloak
        )


async def _keeps_working(source: TokenSource, desk: Desk, keycloak: FakeKeycloak) -> None:
    old = await source.token("filings")
    before = keycloak.key
    try:
        keycloak.key = SigningKey()
        async with serve_filings(desk.settings) as url:
            assert len(await McpFilings(url, source).list_filings(LOAN)) == 3
        assert await source.token("filings") != old
    finally:
        keycloak.key = before


async def test_a_server_that_lets_nobody_in_says_why(desk: Desk, servers: ServerUrls) -> None:
    class Forged(SignedIn):
        async def token(self, server: ServerName, **options: Any) -> Token:
            return replace(await super().token(server, **options), value=SecretStr("a.b.c"))

    with pytest.raises(ToolCallFailed, match="refuses the sign-in of Alice"):
        await McpFilings(servers.filings, Forged(ALICE)).list_filings(LOAN)
    nothing_allowed = SignedIn(ALICE, scopes=frozenset())
    with pytest.raises(ToolCallFailed, match="list_filings failed"):
        await McpFilings(servers.filings, nothing_allowed).list_filings(LOAN)

    away = desk.settings.model_copy(update={"keycloak_host": "127.0.0.2", "keycloak_port": 9})
    async with serve_filings(away) as url:
        filings = McpFilings(url, SignedIn(ALICE))
        with pytest.raises(ServerUnreachable, match="can't check sign-ins now"):
            await filings.list_filings(LOAN)
