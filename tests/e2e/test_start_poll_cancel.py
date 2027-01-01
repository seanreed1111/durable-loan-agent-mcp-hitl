"""Jobs on the whole Compose stack, as somebody with curl would use it after signing in.

It needs a stack with the tiny loan and no job yet:

    docker compose run --build --rm migrate
    uv run desk loan seed loans/tiny-loan.toml
    docker compose up --build --detach --wait
    uv run pytest -m compose
"""

import httpx2
import pytest

from tests.e2e.stack import client_of, follow, run, start

pytestmark = pytest.mark.compose

APPROVE_ALL = "a\na\na\ny\n" + "a\na\ny\n" + "a\na\na\n2026-08-15\ny\n"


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
    follow(client, job, "waiting_for_person")
    client_of("bob").close()  # so that the review has his sign-in
    review = run("desk", "demo", "review", "--as", "bob", typed=APPROVE_ALL)
    assert "Done: 3 filings decided." in review
    assert client.post(f"{job}/resume").status_code == 202
    follow(client, job, "succeeded")
    assert "by bob, " in run("desk", "loan", "terms")
