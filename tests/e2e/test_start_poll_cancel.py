"""Jobs on the whole Compose stack, as somebody with curl would use it after signing in, and the
pages on which bob decides.

It needs a stack with both invented loans and no job yet:

    docker compose run --build --rm migrate
    uv run desk loan seed loans/tiny-loan.toml
    uv run desk loan seed loans/ferry-loan.toml
    docker compose up --build --detach --wait
    uv run pytest -m compose
"""

import asyncio

import httpx2
import pytest

from loan_desk.settings import Settings
from tests.e2e.stack import follow, run, start
from tests.support.browser import Browser
from tests.support.desk_sign_in import sign_in_at_the_desk

pytestmark = pytest.mark.compose


def test_start_poll_cancel_and_approve(client: httpx2.Client) -> None:
    started = start(client)
    assert started.status_code == 202, started.text
    job = started.headers["Location"]
    follow(client, job, "waiting_for_person")
    now = client.get(job).json()
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [filing["changes"] for filing in now["filings"]] == [3, 2, 3]
    assert float(now["spend"]["usd_counted"]) == 0
    assert start(client).status_code == 409

    assert client.post(f"{job}/cancel").json()["state"] == "cancelled"
    *_, withdrawn = follow(client, job, "proposals_withdrawn")
    assert len(withdrawn["details"]["document_ids"]) == 3

    job = start(client).headers["Location"]
    seen = len(follow(client, job, "waiting_for_person"))
    asyncio.run(_approve_all_but_the_mistake(Settings()))
    seen += len(follow(client, job, "waiting_for_person", after=seen))  # nobody resumed it
    (again,) = client.get("/change-sets", params={"status": "pending"}).json()[:1]
    assert (again["job_id"], again["rework_no"]) == (job.removeprefix("/jobs/"), 1)
    assert again["lines"][0]["new_value"]["amount"] == "5000000"
    asyncio.run(_approve_everything(Settings()))
    follow(client, job, "succeeded", after=seen)
    assert client.get(job).json()["not_written"] == []
    assert "by bob, " in run("desk", "loan", "terms")


async def _approve_all_but_the_mistake(settings: Settings) -> None:
    """As bob, in the browser. The third line of the agreement has a zero too many."""
    async with Browser.for_desk(settings) as bob:
        await sign_in_at_the_desk(bob, settings, "bob")
        await bob.open(f"{settings.desk_url}/proposals")
        await bob.follow("credit-agreement")
        assert "USD 50,000,000" in bob.shows()
        answers = bob.choices("approve")
        *_, wrong = answers
        answers |= {wrong: "reject", wrong.replace("answer", "reason"): "A zero too many."}
        await bob.press("Record my decision", **answers)
        assert "2 written, 1 rejected, decided by bob" in bob.shows()


async def _approve_everything(settings: Settings) -> None:
    async with Browser.for_desk(settings) as bob:
        await sign_in_at_the_desk(bob, settings, "bob")
        for filing in ("credit-agreement", "amendment-1", "amendment-2"):
            await bob.open(f"{settings.desk_url}/proposals")
            await bob.follow(filing)
            dates = dict.fromkeys(bob.fields("date"), "2026-08-15")
            await bob.press("Record my decision", **bob.choices("approve"), **dates)
            assert "written, decided by bob" in bob.shows()
