"""The agent's transcripts in Postgres."""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry
from claude_agent_sdk.testing import run_session_store_conformance

from loan_desk.agent.session_store import PostgresSessionStore, has_messages
from loan_desk.jobs.states import Job, LeaseLost, change_state, create_job
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE

pytestmark = pytest.mark.integration


async def _running_job(jobs: JobDesk) -> Job:
    async with jobs.desk.owner.begin() as conn:
        job = await create_job(conn, ALICE, f"loan-{uuid4().hex}", uuid4().hex)
        return await change_state(conn, job.job_id, "running")


def _store(jobs: JobDesk, job: Job) -> PostgresSessionStore:
    return PostgresSessionStore(jobs.worker_engine, job.job_id, job.lease_epoch)


def _entry(kind: str, **fields: Any) -> SessionStoreEntry:
    return {"type": kind, **fields}


KEY: SessionKey = {"project_key": "folder", "session_id": str(uuid4())}


async def test_it_does_what_the_sdk_asks_of_a_store(desk: Desk) -> None:
    async with open_job_desk(desk) as jobs:

        async def make_store() -> SessionStore:
            return cast(SessionStore, _store(jobs, await _running_job(jobs)))

        await run_session_store_conformance(make_store)


async def test_a_line_comes_back_as_it_was(desk: Desk) -> None:
    """Keys in their order, or the model's cache wouldn't recognise the start of the conversation.
    And characters that Postgres has no place for in a text."""
    entry = _entry("user", uuid="1", z=1, a={"y": "a\0b \ud83d \N{EURO SIGN}", "b": [None, 1.50]})
    async with open_job_desk(desk) as jobs:
        store = _store(jobs, await _running_job(jobs))
        await store.append(KEY, [entry])
        loaded = await store.load(KEY)
    assert loaded == [entry]
    assert loaded is not None
    assert list(loaded[0]) == list(entry)
    assert list(cast(dict, loaded[0])["a"]) == ["y", "b"]


async def test_a_batch_that_comes_again_is_stored_once_and_running_totals_never(
    desk: Desk,
) -> None:
    async with open_job_desk(desk) as jobs:
        job = await _running_job(jobs)
        store = _store(jobs, job)
        first, second = _entry("user", uuid="1"), _entry("assistant", uuid="2")
        await store.append(KEY, [_entry("cost-state", total=5)])
        assert await store.load(KEY) is None
        await store.append(KEY, [first])
        await store.append(KEY, [first, _entry("cost-state", total=5), second])
        assert await store.load(KEY) == [first, second]

        other = _store(jobs, await _running_job(jobs))
        assert await other.load(KEY) is None  # another job's


async def test_only_the_newest_run_can_add_to_a_transcript(desk: Desk) -> None:
    async with open_job_desk(desk) as jobs:
        job = await _running_job(jobs)
        old = _store(jobs, job)
        await old.append(KEY, [_entry("mode")])
        async with jobs.worker_engine.begin() as conn:
            session_id = uuid4()
            assert not await has_messages(conn, job.job_id, session_id)
            await change_state(conn, job.job_id, "queued")
            now = await change_state(conn, job.job_id, "running")
        with pytest.raises(LeaseLost):
            await old.append(KEY, [_entry("user", uuid="late")])
        new = _store(jobs, now)
        await new.append(KEY, [_entry("user", uuid="new")])
        loaded = await new.load(KEY)
        assert loaded is not None
        assert [entry.get("uuid") for entry in loaded] == [None, "new"]


async def test_a_character_that_postgres_has_no_text_for_does_no_harm(desk: Desk) -> None:
    async with open_job_desk(desk) as jobs:
        job = await _running_job(jobs)
        store = _store(jobs, job)
        entry = _entry("user", uuid="1", message={"content": "a \x00 in it, and \ud800"})
        await store.append(KEY, [entry])
        assert await store.load(KEY) == [entry]
        async with jobs.worker_engine.begin() as conn:
            assert await has_messages(conn, job.job_id, UUID(KEY["session_id"]))
