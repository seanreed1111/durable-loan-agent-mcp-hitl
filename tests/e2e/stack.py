"""The running Compose stack, for the tests in this folder."""

import asyncio
import subprocess
import time
from typing import Any
from uuid import uuid4

import httpx2

from loan_desk.settings import Settings
from tests.support import LOAN, ROOT
from tests.support.browser import Browser
from tests.support.desk_sign_in import headers_of, sign_in_at_the_desk

API = "http://127.0.0.1:8000"


def client_of(person: str) -> httpx2.Client:
    """Signs this person in, and gives a client that acts in their new session."""

    async def sign_in() -> dict[str, str]:
        settings = Settings()
        async with Browser.for_desk(settings) as browser:
            await sign_in_at_the_desk(browser, settings, person)
            return headers_of(browser)

    headers = asyncio.run(sign_in())
    return httpx2.Client(base_url=API, trust_env=False, timeout=10, headers=headers)


def run(*command: str, typed: str = "") -> str:
    done = subprocess.run(
        command, cwd=ROOT, input=typed, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def start(client: httpx2.Client) -> httpx2.Response:
    return client.post("/jobs", json={"loan_id": LOAN}, headers={"Idempotency-Key": uuid4().hex})


def follow(client: httpx2.Client, job: str, until: str, *, after: int = 0) -> list[dict[str, Any]]:
    """Follow a job by its events until one of this kind, and give them all."""
    events: list[dict[str, Any]] = []
    deadline = time.monotonic() + 60
    while not events or events[-1]["kind"] != until:
        assert time.monotonic() < deadline, events
        seen = events[-1]["event_no"] if events else after
        events += client.get(f"{job}/events", params={"after": seen}).json()["events"]
        time.sleep(0.2)
    assert [event["event_no"] for event in events] == [after + n + 1 for n in range(len(events))]
    return events
