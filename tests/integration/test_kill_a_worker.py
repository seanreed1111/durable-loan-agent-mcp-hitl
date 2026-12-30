"""Workers in processes of their own, killed with SIGKILL at the points where it hurts most.

Two workers wait for jobs, as in Compose. One takes the job and is killed. Nobody tells the other
one, and nobody starts anything again.
"""

import asyncio
import contextlib
import json
import signal
import sys
from asyncio.subprocess import PIPE, STDOUT, Process
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import pytest

from loan_desk.agent.options import ServerUrls
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import Block, Request, ScriptedApi
from loan_desk.loanbook.models import ChangeSet
from loan_desk.settings import FaultPoint
from tests.integration.agent_support import begins_with, blocks, tool_results
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import LOAN, ROOT, TINY_LOAN_SCRIPT
from tests.support.sign_ins import let_agent_work_for

pytestmark = pytest.mark.integration


class Worker:
    """One process, and what it has said so far."""

    def __init__(self, process: Process) -> None:
        self.process = process
        self.log: list[str] = []
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.process.stdout is not None
        async for line in self.process.stdout:
            self.log.append(line.decode())

    def has_said(self, words: str) -> bool:
        return any(words in line for line in self.log)

    async def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()
        await self.process.wait()
        await self._reading


class Workers:
    """The one that will be killed, and the one that takes over from it.

    The second starts once the first is in the middle of the job. A slow computer could otherwise
    make the first look dead too early, and then the job would move on before the kill.
    """

    def __init__(self, jobs: JobDesk, servers: ServerUrls, api: ScriptedApi, folder: Path) -> None:
        self.jobs = jobs
        self.api = api
        self.agent_folder = folder / "agent"
        self._settings = {
            **jobs.desk.settings.model_dump(mode="json", exclude=_NOT_FOR_IT | _SECRETS),
            **{name: getattr(jobs.desk.settings, name).get_secret_value() for name in _SECRETS},
            "filings_url": servers.filings,
            "loanbook_url": servers.loan_book,
            "agent_folder": str(self.agent_folder),
            "worker_heartbeat_seconds": 1,
        }
        self.running: list[Worker] = []

    async def start_first(self, **settings: Any) -> Worker:
        return await self._start(settings)

    async def start_second(self, **settings: Any) -> Worker:
        """It takes a worker for dead after four seconds of silence, and not after a minute."""
        return await self._start({"worker_stalled_after_seconds": 4} | settings)

    async def start_first_and_hold_it(self, point: FaultPoint, **settings: Any) -> Worker:
        return await self.start_first(allows_fault_injection=True, fault_point=point, **settings)

    async def _start(self, settings: dict[str, Any]) -> Worker:
        arguments = {"model_url": self.api.url, "settings": self._settings | settings}
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-m", "tests.integration.worker_process", json.dumps(arguments)),
            cwd=ROOT,
            stdout=PIPE,
            stderr=STDOUT,
        )
        worker = Worker(process)
        self.running.append(worker)
        await self.until(lambda: worker.has_said("Waiting"))
        return worker

    async def until(self, condition, seconds: float = 60) -> None:
        async with asyncio.timeout(seconds):
            while not condition():  # noqa: ASYNC110
                await asyncio.sleep(0.02)

    def agents(self) -> list[Path]:
        """The Claude Code processes of either worker."""
        found: list[Path] = []
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):  # it ended in the meantime
                if (process / "cwd").readlink() == self.agent_folder:
                    found.append(process)
        return found


_SECRETS = {"worker_db_password", "agent_client_secret", "agent_tokens_key"}
# A worker does its job without these, as in Compose.
_NOT_FOR_IT = {
    *(f"{name}_db_password" for name in ("owner", "loanbook", "filings", "api")),
    "web_client_secret",
    "web_tokens_key",
}


class Model:
    """Follows the script, unless a test has it do something else first."""

    def __init__(self) -> None:
        self.follow = ScriptedModel(read_script(TINY_LOAN_SCRIPT))
        self.before: Callable[[Request], None] = lambda _: None

    def __call__(self, request: Request) -> list[Block]:
        self.before(request)
        return self.follow(request)


@pytest.fixture
def model() -> Model:
    return Model()


@pytest.fixture
async def workers(
    desk: Desk, servers: ServerUrls, model: Model, tmp_path: Path
) -> AsyncGenerator[Workers]:
    await let_agent_work_for(desk.settings, "alice")
    with ScriptedApi(model) as api:
        async with open_job_desk(desk) as jobs:
            workers = Workers(jobs, servers, api, tmp_path)
            yield workers
            for worker in workers.running:
                await worker.kill()


def _content(change_set: ChangeSet) -> dict:
    """Without the ids, which are new each time."""
    ids = {"change_id", "base_change_id"}
    return change_set.model_dump(
        exclude={
            "change_set_id": True,
            "job_id": True,
            "payload_sha256": True,
            "lines": {"__all__": ids},
        }
    )


@pytest.mark.parametrize(
    ("point", "document_id"),
    [
        ("before_proposal", "credit-agreement"),
        ("after_proposal", "amendment-1"),
        ("before_checkpoint", "amendment-1"),
        ("before_checkpoint", "amendment-2"),
        ("between_filings", "amendment-1"),
    ],
)
async def test_a_job_whose_worker_is_killed_ends_like_any_other(
    workers: Workers, point: FaultPoint, document_id: str
) -> None:
    victim = await workers.start_first_and_hold_it(point, fault_document_id=document_id)
    jobs = workers.jobs
    job = await jobs.started()
    await workers.until(lambda: victim.has_said("held_by_a_fault"))
    other = await workers.start_second()
    asked = len(workers.api.requests)
    if point != "between_filings":
        assert workers.agents()  # it dies in the middle of a turn
    await victim.kill()
    assert victim.process.returncode == -signal.SIGKILL
    done = await jobs.until(job, "waiting_for_person", "failed")

    assert (done["state"], done["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [f["changes"] for f in done["filings"]] == [3, 2, 3]
    assert other.has_said("lost_job_put_back")
    assert other.has_said("job_left")
    found = await jobs.desk.loan_book.get_change_sets(LOAN)
    assert len(found) == 3  # and nothing twice
    clean = await jobs.desk.run_agent()
    assert [_content(s) for s in found] == [_content(s) for s in clean]
    if (point, document_id) == ("before_checkpoint", "amendment-2"):
        assert len(workers.api.requests) == asked  # all was submitted, so nobody asks the model


async def test_the_next_worker_goes_on_with_the_same_conversation(
    workers: Workers, model: Model
) -> None:
    """Its first request begins with what the killed one had sent. So the model's prompt cache still
    helps, and at most the last exchange has to be repeated."""
    held = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def hold_the_twelfth(_: Request) -> None:
        if len(workers.api.requests) == 12:
            loop.call_soon_threadsafe(held.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()

    model.before = hold_the_twelfth
    try:
        victim = await workers.start_first()
        job = await workers.jobs.started()
        await asyncio.wait_for(held.wait(), 60)
        await workers.start_second()
        await victim.kill()
        await workers.until(lambda: not workers.agents(), 15)  # Claude Code dies with it
        done = await workers.jobs.until(job, "waiting_for_person", "failed")
    finally:
        release.set()
    assert done["waiting_for"] == ["approval"]
    sent = [blocks(request) for request in workers.api.requests]
    # The twelfth never got an answer. The one before it did, and that much was stored for sure.
    assert begins_with(sent[12], sent[10])
    assert "begun before and not finished" in sent[12][-1]
    (attempt,) = [f["attempts"] for f in done["filings"] if f["document_id"] == "amendment-1"]
    assert attempt == 2
    events = (await workers.jobs.get(f"{job}/events"))["events"]
    begun = [e["details"] for e in events if e["kind"] == "filing_started"]
    assert [b["resumes_conversation"] for b in begun] == [False, True, True, True]


async def test_the_setting_says_how_many_tries_there_are(workers: Workers) -> None:
    victim = await workers.start_first_and_hold_it("after_proposal")
    job = await workers.jobs.started()
    await workers.until(lambda: victim.has_said("held_by_a_fault"))
    await workers.start_second(step_max_attempts=1)
    await victim.kill()
    failed = await workers.jobs.until(job, "waiting_for_person", "failed")
    assert failed["problem"] == (
        "The agent didn't finish credit-agreement in 1 tries. The last one: its worker was stopped."
    )


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM desk.session_entries",
        'UPDATE desk.session_entries SET entry = \'{"type": "user", "message": 7}\'',
        "DELETE FROM desk.session_entries WHERE mod(entry_no, 3) = 0",
    ],
    ids=["lost", "nonsense", "holes"],
)
async def test_a_damaged_transcript_costs_work_but_not_the_job(
    workers: Workers, damage: str
) -> None:
    victim = await workers.start_first_and_hold_it(
        "before_proposal", fault_document_id="amendment-1"
    )
    jobs = workers.jobs
    job = await jobs.started()
    await workers.until(lambda: victim.has_said("held_by_a_fault"))
    await victim.kill()
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(damage)
    await workers.start_second()
    done = await jobs.until(job, "waiting_for_person", "failed")
    assert done["waiting_for"] == ["approval"], done
    assert [f["changes"] for f in done["filings"]] == [3, 2, 3]
    kinds = await jobs.kinds(job)
    assert kinds.count("conversation_lost") == (1 if damage.endswith("entries") else 0)


async def test_a_worker_that_was_only_paused_cant_write_anything_more(
    workers: Workers, model: Model
) -> None:
    """As after a laptop was asleep, but for one of two workers. Its agent is in the middle of a
    model request, and the answer that then arrives tells it to propose something."""
    held, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def hold_the_first_proposal(request: Request) -> None:
        (block,) = model.follow(request)
        if block.get("name") == "mcp__loanbook__propose_changes" and not held.is_set():
            loop.call_soon_threadsafe(held.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()

    model.before = hold_the_first_proposal
    jobs = workers.jobs
    try:
        paused = await workers.start_first()
        job = await jobs.started()
        await asyncio.wait_for(held.wait(), 60)
        other = await workers.start_second()
        # So that it isn't writing just now, or it would hold the job's row for 15 seconds more.
        await asyncio.sleep(0.5)
        paused.process.send_signal(signal.SIGSTOP)
        done = await jobs.until(job, "waiting_for_person", "failed")
        assert done["waiting_for"] == ["approval"]
        before = await jobs.desk.loan_book.get_change_sets(LOAN)
        transcripts = await jobs.desk.count("desk.session_entries")
        events = await jobs.kinds(job)
        release.set()  # its Claude Code wasn't paused, and calls the tool now
        await workers.until(lambda: any("superseded" in line for line in _refusals(workers)))
        paused.process.send_signal(signal.SIGCONT)
        await workers.until(lambda: paused.has_said("agent_stopped"))
        await workers.until(lambda: not workers.agents())
    finally:
        release.set()
    assert await jobs.desk.loan_book.get_change_sets(LOAN) == before
    assert await jobs.desk.count("desk.session_entries") == transcripts
    assert await jobs.kinds(job) == events
    # It is a worker like any other again: it does what is left of this job, and takes the next one.
    await other.kill()
    await jobs.post(f"{job}/cancel")
    async with asyncio.timeout(40):
        while await jobs.proposals() != ["withdrawn"] * 3:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
    another = await jobs.started()
    done = await jobs.until(another, "waiting_for_person", "failed")
    assert [f["changes"] for f in done["filings"]] == [3, 2, 3]


def _refusals(workers: Workers) -> list[str]:
    last = workers.api.requests[-1]
    return [json.dumps(result) for result in tool_results(last) if result.get("is_error")]
