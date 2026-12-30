"""A job works with the kept sign-in of the person who started it. This is the real agent loop."""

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
from loan_desk.auth.file_token_source import saved_sign_ins
from loan_desk.auth.scopes import ServerName
from loan_desk.jobs.states import Job
from loan_desk.loanbook.models import Actor
from loan_desk.mcp_client import McpFilings, McpJobBook, ServerUnreachable, ToolCallFailed
from loan_desk.mcp_servers.serving import serve_filings
from loan_desk.ports import SignInNeeded, Token
from tests.integration.agent_support import FAKE_KEY
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, LOAN, TINY_LOAN_SCRIPT, ZOE
from tests.support.fake_keycloak import FakeKeycloak, SigningKey
from tests.support.tokens import SignedIn

pytestmark = pytest.mark.integration


@pytest.fixture
async def jobs(
    desk: Desk, servers: ServerUrls, keycloak: FakeKeycloak, tmp_path: Path
) -> AsyncGenerator[JobDesk]:
    """As ``desk worker`` puts it together, with Alice signed in for the agent."""
    folder = tmp_path / "sign-in"
    keycloak.save_sign_in(folder, "alice", "desk-agent")
    settings = desk.settings.model_copy(update={"sign_in_folder": folder})
    sign_ins = saved_sign_ins(settings, "desk-agent")

    async def who_started(job: Job) -> Actor:
        return (await sign_ins(job.started_by_name).token("loanbook")).actor

    with ScriptedApi(ScriptedModel(read_script(TINY_LOAN_SCRIPT))) as api:
        async with open_job_desk(desk) as job_desk:
            model = ModelConnection(base_url=api.url, api_key=FAKE_KEY)
            job_desk.agent = SdkAgentRunner(
                model, servers, sign_ins, working_folder=tmp_path / "agent"
            )
            job_desk.book = McpJobBook(servers.loan_book, sign_ins("alice"))
            job_desk.people = who_started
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
        for table in ("session_entries", "job_events", "jobs", "job_steps", "model_usage")
        for row in await jobs.desk.rows(f"SELECT * FROM desk.{table}")
    ]
    kept += [str(dict(row)) for row in await jobs.desk.rows("SELECT * FROM audit.events")]
    assert len(kept) > 20
    assert not [text for text in kept if "eyJ" in text or "Bearer" in text]
    assert "eyJ" not in json.dumps(await jobs.get(job))


async def test_a_job_whose_sign_in_has_ended_says_so_and_goes_on_after_a_new_one(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    job = await jobs.started()
    keycloak.has_ended = True
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert failed["problem"].startswith("The sign-in of Alice has ended. Sign in again: uv run")
    assert await jobs.proposals() == []

    keycloak.has_ended = False
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


async def test_no_filing_is_started_that_the_sign_in_wont_outlast(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    """Claude Code can't renew its token, and a filing may take 20 minutes."""
    keycloak.token_seconds = 20 * 60
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert "The sign-in of Alice is almost over." in failed["problem"]
    assert failed["spend"]["replies"] == 0


async def test_somebody_who_isnt_an_analyst_cant_have_the_agent_work(
    jobs: JobDesk, keycloak: FakeKeycloak
) -> None:
    subject, name, _ = keycloak.people["alice"]
    keycloak.people["alice"] = (subject, name, {"approver"})
    job = await jobs.started()
    await jobs.work()
    problem = (await jobs.get(job))["problem"]
    assert "Alice can't have loanbook:propose: that needs the role analyst" in problem


async def test_a_cancelled_job_takes_its_proposals_back_after_the_next_sign_in(
    jobs: JobDesk, keycloak: FakeKeycloak, tmp_path: Path
) -> None:
    job = await jobs.started()
    await jobs.work()
    (tmp_path / "sign-in" / "desk-agent" / "alice.json").unlink()
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    assert (await jobs.get(job))["state"] == "cancelled"
    assert await jobs.proposals() == ["pending"] * 3  # the queue tries again, for half an hour
    *_, last = (await jobs.get(f"{job}/events"))["events"]
    assert last["kind"] == "proposals_still_open"
    assert "Alice isn't signed in for desk-agent. Sign in again:" in last["details"]["problem"]
    with pytest.raises(SignInNeeded):  # the second try
        await jobs.worker().withdraw(UUID(job.removeprefix("/jobs/")))
    assert (await jobs.kinds(job)).count("proposals_still_open") == 1

    keycloak.save_sign_in(tmp_path / "sign-in", "alice", "desk-agent")
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    assert await jobs.proposals() == ["withdrawn"] * 3


async def test_nobody_works_on_a_job_with_somebody_elses_sign_in(
    jobs: JobDesk, servers: ServerUrls, tmp_path: Path
) -> None:
    book = McpJobBook(servers.loan_book, SignedIn(ZOE))
    with pytest.raises(SignInNeeded, match="This sign-in is of Zoe, not of Alice"):
        await book.start_run(ALICE, uuid4(), LOAN, 1)

    model = ModelConnection(base_url="http://127.0.0.1:9", api_key=FAKE_KEY)
    jobs.agent = SdkAgentRunner(
        model, servers, lambda _: SignedIn(ZOE), working_folder=tmp_path / "agent"
    )
    job = await jobs.started()
    await jobs.work()
    assert "isn't of the person whose job this is" in (await jobs.get(job))["problem"]


async def test_a_token_that_a_server_refuses_is_replaced(
    desk: Desk, keycloak: FakeKeycloak, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keycloak has a new key since, and the server has already seen it."""
    monkeypatch.setattr("loan_desk.auth.verifier._LOOKS_AGAIN_AFTER", dt.timedelta(0))
    keycloak.save_sign_in(tmp_path, "alice", "desk-agent")
    settings = desk.settings.model_copy(update={"sign_in_folder": tmp_path})
    source = saved_sign_ins(settings, "desk-agent")("alice")
    old = await source.token("filings")
    before = keycloak.key
    try:
        keycloak.key = SigningKey()
        async with serve_filings(settings) as url:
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
