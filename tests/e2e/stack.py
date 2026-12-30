"""The running Compose stack, for the tests in this folder."""

import subprocess
import time
from typing import Any
from uuid import uuid4

import httpx2

from tests.support import LOAN, ROOT

API = "http://127.0.0.1:8000"


def run(*command: str, typed: str = "") -> str:
    done = subprocess.run(
        command, cwd=ROOT, input=typed, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def start(client: httpx2.Client) -> httpx2.Response:
    return client.post("/jobs", json={"loan_id": LOAN}, headers={"Idempotency-Key": uuid4().hex})


def follow(client: httpx2.Client, job: str, until: str) -> list[dict[str, Any]]:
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
