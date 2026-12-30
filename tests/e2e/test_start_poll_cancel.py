"""Jobs on the whole Compose stack, as somebody with curl would use it.

It needs a stack with the tiny loan and no job yet:

    docker compose run --build --rm migrate
    uv run desk loan seed loans/tiny-loan.toml
    docker compose up --build --detach --wait
    uv run pytest -m compose
"""

import subprocess
import time
from typing import Any
from uuid import uuid4

import httpx2
import pytest

from tests.support import LOAN, ROOT

pytestmark = pytest.mark.compose

API = "http://127.0.0.1:8000"
APPROVE_ALL = "a\na\na\ny\n" + "a\na\ny\n" + "a\na\na\n2026-08-15\ny\n"


@pytest.fixture
def client():
    with httpx2.Client(base_url=API, trust_env=False, timeout=10) as client:
        yield client


def _start(client: httpx2.Client) -> httpx2.Response:
    return client.post("/jobs", json={"loan_id": LOAN}, headers={"Idempotency-Key": uuid4().hex})


def _poll(client: httpx2.Client, job: str, until: str) -> list[dict[str, Any]]:
    """Follow a job by its events until one of this kind, and give them all."""
    events: list[dict[str, Any]] = []
    deadline = time.monotonic() + 60
    while not events or events[-1]["kind"] != until:
        assert time.monotonic() < deadline, events
        after = events[-1]["event_no"] if events else 0
        events += client.get(f"{job}/events", params={"after": after}).json()["events"]
        time.sleep(0.2)
    assert [event["event_no"] for event in events] == list(range(1, len(events) + 1))
    return events


def test_start_poll_cancel_and_approve(client: httpx2.Client) -> None:
    started = _start(client)
    assert started.status_code == 202, started.text
    job = started.headers["Location"]
    _poll(client, job, "waiting_for_person")
    now = client.get(job).json()
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [filing["changes"] for filing in now["filings"]] == [3, 2, 3]
    assert float(now["spend"]["usd_counted"]) == 0
    assert _start(client).status_code == 409

    assert client.post(f"{job}/cancel").json()["state"] == "cancelled"
    *_, withdrawn = _poll(client, job, "proposals_withdrawn")
    assert len(withdrawn["details"]["document_ids"]) == 3

    job = _start(client).headers["Location"]
    _poll(client, job, "waiting_for_person")
    review = _desk("demo", "review", "--as", "Dana", typed=APPROVE_ALL)
    assert "Done: 3 filings decided." in review
    assert client.post(f"{job}/resume").status_code == 202
    _poll(client, job, "succeeded")
    assert "by Dana" in _desk("loan", "terms")


def _desk(*command: str, typed: str = "") -> str:
    done = subprocess.run(
        ["desk", *command], cwd=ROOT, input=typed, capture_output=True, text=True, check=True
    )
    return done.stdout
