"""Kills a worker of the Compose stack in the middle of a job. The other one has to finish it.

The kill is `docker kill`, which is a SIGKILL. Nothing else is done to help: Docker isn't told to
restart the killed worker, and the test checks that it didn't. The stack has to be up, as for
``test_start_poll_cancel.py``. The workers are started again with a fault that holds the first one
at the chosen point, and put back as they were at the end.
"""

import json
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tests.e2e.stack import follow, run, start

pytestmark = pytest.mark.compose

COMPOSE = ("docker", "compose")
WITH_A_FAULT = (*COMPOSE, "--env-file", ".env", "--env-file", "tests/e2e/kill-a-worker.env")
POINTS = ("before_proposal", "after_proposal", "before_checkpoint", "between_filings")


AGAIN = ("up", "--detach", "--wait", "--force-recreate", "--no-deps", "worker")


@pytest.fixture(scope="module", autouse=True)
def the_usual_workers_afterwards() -> Generator[None]:
    yield
    run(*COMPOSE, *AGAIN)


@pytest.fixture(params=POINTS)
def two_workers(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    point = tmp_path / "fault-point.env"
    point.write_text(f"DESK_FAULT_POINT={request.param}\n")
    run(*WITH_A_FAULT, "--env-file", str(point), *AGAIN)


def test_the_other_worker_finishes_the_job(client: httpx2.Client, two_workers: None) -> None:
    before = _workers()
    assert [state["State"]["Status"] for state in before.values()] == ["running"] * 2
    started = start(client)
    assert started.status_code == 202, started.text
    job = started.headers["Location"]
    victim = _who_is_held()
    run("docker", "kill", victim)

    events = follow(client, job, "waiting_for_person")
    assert "its worker stopped without a word" in json.dumps(events)
    now = client.get(job).json()
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [(f["document_id"], f["changes"]) for f in now["filings"]] == [
        ("credit-agreement", 3),
        ("amendment-1", 2),
        ("amendment-2", 3),
    ]
    assert now["filings"][0]["attempts"] == 1  # it was done, so nobody did it again

    after = _workers()
    assert after.keys() == before.keys()
    for name, state in after.items():
        is_victim = name == victim
        assert state["State"]["Status"] == ("exited" if is_victim else "running")
        assert state["RestartCount"] == 0
        if is_victim:
            assert state["State"]["ExitCode"] == 137  # 128 and SIGKILL
        else:
            assert state["State"]["StartedAt"] == before[name]["State"]["StartedAt"]

    # Leave the loan as it was. The worker that is left does this too.
    assert client.post(f"{job}/cancel").json()["state"] == "cancelled"
    *_, withdrawn = follow(client, job, "proposals_withdrawn")
    assert len(withdrawn["details"]["document_ids"]) == 3


def _workers() -> dict[str, dict[str, Any]]:
    """What Docker knows about each of them, by name."""
    ids = run(*COMPOSE, "ps", "--all", "--quiet", "worker").split()
    return {c["Name"].removeprefix("/"): c for c in json.loads(run("docker", "inspect", *ids))}


def _who_is_held() -> str:
    """The name of the worker that says it is held at the fault."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for name in _workers():
            if "held_by_a_fault" in run("docker", "logs", name):
                return name
        time.sleep(0.2)
    raise AssertionError(run(*COMPOSE, "logs", "worker"))
