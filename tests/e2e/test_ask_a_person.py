"""A question on the whole Compose stack: the agent asks, alice answers on the page, and the same
job goes on. test_start_poll_cancel.py says how to start the stack.
"""

import asyncio
from uuid import uuid4

import httpx2
import pytest

from loan_desk.settings import Settings
from tests.e2e.stack import follow
from tests.support import FERRY
from tests.support.browser import Browser
from tests.support.desk_sign_in import sign_in_at_the_desk

pytestmark = pytest.mark.compose


def test_a_question_is_answered_and_the_job_finishes(client: httpx2.Client) -> None:
    started = client.post(
        "/jobs", json={"loan_id": FERRY}, headers={"Idempotency-Key": uuid4().hex}
    )
    assert started.status_code == 202, started.text
    job = started.headers["Location"]
    seen = len(follow(client, job, "waiting_for_person"))
    now = client.get(job).json()
    assert now["waiting_for"] == ["approval", "question"]
    (question,) = now["open_questions"]

    asyncio.run(_answer(Settings(), question["form_id"]))
    seen += len(follow(client, job, "waiting_for_person", after=seen))  # nobody resumed it
    assert client.get(job).json()["waiting_for"] == ["approval"]
    asyncio.run(_approve(Settings()))
    follow(client, job, "succeeded", after=seen)
    (answered,) = client.get("/forms", params={"state": "answered"}).json()
    assert (answered["answer"]["choice"], answered["answered_by"]) == ("passage_2", "alice")


async def _answer(settings: Settings, form_id: str) -> None:
    async with Browser.for_desk(settings) as alice:
        await sign_in_at_the_desk(alice, settings, "alice")
        await alice.open(f"{settings.desk_url}/questions/{form_id}")
        await alice.press("Send my answer", choice="passage_2", note="The bank says so.")
        assert "Answered by alice" in alice.shows()


async def _approve(settings: Settings) -> None:
    async with Browser.for_desk(settings) as bob:
        await sign_in_at_the_desk(bob, settings, "bob")
        for filing in ("loan-agreement", "waiver-letter", "amendment-agreement"):
            await bob.open(f"{settings.desk_url}/proposals")
            await bob.follow(filing)
            await bob.press("Record my decision", **bob.choices("approve"))
            assert "written, decided by bob" in bob.shows()
