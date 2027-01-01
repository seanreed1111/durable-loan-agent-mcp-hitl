"""The job API, killed with SIGKILL after the loan book has recorded a decision and before the job
hears of it, or right after it has saved an answer. Nobody sends it again, and nobody resumes the
job.
"""

import asyncio
import signal
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from typing import Any

import pytest

from loan_desk.agent.options import ServerUrls
from tests.integration.conftest import Desk
from tests.integration.job_support import open_job_desk
from tests.integration.running import Running, start_module
from tests.integration.site_support import PASSWORD
from tests.support import FERRY, free_port
from tests.support.browser import Browser
from tests.support.desk_sign_in import sign_in_at_the_desk
from tests.support.fake_keycloak import FakeKeycloak

pytestmark = pytest.mark.integration

SECRETS = (
    *("api_db_password", "agent_client_secret", "web_client_secret"),
    *("agent_tokens_key", "web_tokens_key"),
)
NOT_FOR_IT = {f"{name}_db_password" for name in ("owner", "loanbook", "filings", "worker")}


class Apis:
    def __init__(self, desk: Desk, servers: ServerUrls) -> None:
        self.settings = desk.settings.model_copy(
            update={
                "api_port": free_port(),
                "filings_url": servers.filings,
                "loanbook_url": servers.loan_book,
            }
        )
        self.running: list[Running] = []

    async def start(self, **changes: Any) -> Running:
        settings = {
            **self.settings.model_dump(mode="json", exclude={*NOT_FOR_IT, *SECRETS}),
            **{name: getattr(self.settings, name).get_secret_value() for name in SECRETS},
        }
        api = await start_module("api_process", {"settings": settings | changes})
        self.running.append(api)
        await api.until_it_says("Listening")
        return api


@pytest.fixture
async def apis(desk: Desk, servers: ServerUrls) -> AsyncGenerator[Apis]:
    apis = Apis(desk, servers)
    yield apis
    for api in apis.running:
        await api.kill()


async def test_a_job_hears_of_a_decision_although_the_api_was_killed(
    desk: Desk, apis: Apis, keycloak: FakeKeycloak
) -> None:
    async with open_job_desk(desk) as jobs, AsyncExitStack() as stack:
        job = await jobs.started()
        await jobs.work()
        api = await apis.start(allows_fault_injection=True, fault_point="after_decision")
        bob = await stack.enter_async_context(Browser.for_desk(apis.settings))
        await sign_in_at_the_desk(bob, apis.settings, "bob", password=PASSWORD)
        agreement = await jobs.latest("credit-agreement")
        await bob.open(f"{apis.settings.desk_url}/proposals/{agreement.change_set_id}")
        answers = {f"answer-{line.change_id}": "approve" for line in agreement.lines}
        wrong = agreement.lines[2].change_id
        answers |= {f"answer-{wrong}": "reject", f"reason-{wrong}": "A zero too many."}
        pressed = asyncio.create_task(bob.press("Record my decision", **answers))
        await api.until_it_says("held_by_a_fault")
        await api.kill()
        assert api.process.returncode == -signal.SIGKILL
        await asyncio.gather(pressed, return_exceptions=True)  # he gets no answer
        assert await desk.count("loanbook.term_versions") == 2
        assert (await jobs.get(job))["state"] == "waiting_for_person"

        await apis.start()
        assert (await jobs.until(job, "queued"))["state"] == "queued"
        await jobs.work()
        better = await jobs.latest("credit-agreement")
        assert (better.revision, better.status) == (2, "pending")
        assert await desk.count("loanbook.term_versions") == 2
        decided = [
            event
            for event in (await jobs.get(f"{job}/events"))["events"]
            if event["kind"] == "filing_decided"
        ]
        assert len(decided) == 1


async def test_an_answer_counts_although_the_api_was_killed(
    desk: Desk, apis: Apis, keycloak: FakeKeycloak
) -> None:
    async with open_job_desk(desk) as jobs, AsyncExitStack() as stack:
        await jobs.add_ferry_loan()
        job = await jobs.started(FERRY)
        await jobs.work()
        (question,) = await jobs.questions()
        api = await apis.start(allows_fault_injection=True, fault_point="after_answer")
        alice = await stack.enter_async_context(Browser.for_desk(apis.settings))
        await sign_in_at_the_desk(alice, apis.settings, "alice", password=PASSWORD)
        await alice.open(f"{apis.settings.desk_url}/questions/{question['form_id']}")
        pressed = asyncio.create_task(
            alice.press("Send my answer", choice="passage_2", note="The bank says so.")
        )
        await api.until_it_says("held_by_a_fault")
        await api.kill()
        await asyncio.gather(pressed, return_exceptions=True)  # she gets no answer

        await jobs.work()  # by a worker, and with no API at all
        assert (await jobs.get(job))["waiting_for"] == ["approval"]
        waiver = await jobs.latest("waiver-letter", FERRY)
        assert str(waiver.lines[0].effective_from) == "2023-11-13"

        await apis.start()
        again = await alice.press("Send my answer", choice="passage_2", note="The bank says so.")
        assert again.status_code == 200
        assert "Passage 2. Note:" in alice.shows()
        assert (await jobs.kinds(job)).count("question_answered") == 1
