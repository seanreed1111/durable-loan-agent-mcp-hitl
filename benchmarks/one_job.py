"""Runs one job of the kill benchmark, kills its workers, and judges how it ended.

The queue, the workers, Claude Code, both MCP servers, Postgres and SIGKILL are real. The model is a
script in this process, which is how the benchmark counts its requests and knows when to kill. The
kills inside a tool call are timed by a small piece in front of each server, which sees a call
arrive and an answer leave.

A kill is only counted once it has landed: the worker ended by SIGKILL, and no Claude Code of it is
left. If anything goes wrong with the benchmark itself, ``BenchmarkFault`` says so. Such a job has
no result, and is run again.
"""

import asyncio
import contextlib
import json
import shutil
import signal
import sys
import time
from asyncio.subprocess import PIPE, STDOUT, Process
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from benchmarks.fictional_loan import LOAN_ID, ROOT, Answer, duplicates, what_is_wrong
from benchmarks.kill_points import KillPlan, Where
from loan_desk.agent.scripted import Script, ScriptedModel, asks_for_summary
from loan_desk.agent.scripted_api import ApiError, Block, Request, ScriptedApi
from loan_desk.audit.verify import check_log
from loan_desk.db import open_engine
from loan_desk.jobs.control import start_job
from loan_desk.jobs.events import events_after
from loan_desk.jobs.queue import ProcrastinateQueue
from loan_desk.jobs.states import Job, find_job
from loan_desk.mcp_servers.serving import open_loan_book, serve_filings, serve_loan_book
from loan_desk.settings import Settings
from tests.support.sign_ins import let_agent_work_for

Arm = Literal["with_checkpoints", "without_checkpoints"]
ARMS: tuple[Arm, ...] = ("with_checkpoints", "without_checkpoints")

HEARTBEAT_SECONDS = 1
STALLED_AFTER_SECONDS = 4
NOTHING_HAPPENED_FOR_SECONDS = 120  # no request, no kill and no end: the benchmark is stuck
_KILL_LANDS_WITHIN_SECONDS = 20
_LOOKS_EVERY_SECONDS = 0.1
# finish_filing runs in the worker. The first thing that it does is to ask the loan book this.
_ARRIVES_AS = {"mcp__job__finish_filing": "get_change_sets"}
# If the benchmark is killed itself, Linux ends its workers, and they their agents.
_ENDS_WITH_US = ("setpriv", "--pdeathsig", "KILL") if shutil.which("setpriv") else ()
_SECRETS = ("worker_db_password", "agent_client_secret", "agent_tokens_key")
# What a worker has no use for, and doesn't get in Compose either.
_NOT_FOR_A_WORKER = {
    *(f"{name}_db_password" for name in ("owner", "loanbook", "filings", "api")),
    "web_client_secret",
    "web_tokens_key",
}


class BenchmarkFault(Exception):
    """The benchmark didn't do what it should. This says nothing about the job."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Kill(_Frozen):
    """One that landed."""

    request: int
    where: Where
    tool: str | None
    seconds_until_next_request: float | None  # None if the job needed no more


class JobResult(_Frozen):
    """How one job ended. It is completed if all four of these are true."""

    reached_approval: bool  # within the budget
    is_right: bool  # its proposals are the answers, exactly
    has_no_duplicates: bool
    audit_log_is_intact: bool

    requests: int
    budget: int
    ran_out_of_budget: bool
    kills: tuple[Kill, ...]
    summaries: int  # of a conversation that got too long
    state: str
    problems: tuple[str, ...]
    seconds: float

    @property
    def is_completed(self) -> bool:
        return (
            self.reached_approval
            and self.is_right
            and self.has_no_duplicates
            and self.audit_log_is_intact
        )


@dataclass(frozen=True)
class Trial:
    """What a job is put through."""

    plan: KillPlan
    budget: int  # model requests, those that end with a kill included
    skips_checkpoints: bool


async def run_job(
    settings: Settings,
    script: Script,
    answers: Mapping[str, Answer],
    trial: Trial,
    folder: Path,
) -> JobResult:
    """``settings`` are for a database of its own, with the loan in it and no job yet. ``folder`` is
    for this job alone, and gets the workers' log."""
    alice = await let_agent_work_for(settings, "alice")
    bench = _Bench(trial, script, folder)
    async with (
        serve_filings(settings, wrap=bench.listen_to) as filings,
        serve_loan_book(settings, wrap=bench.listen_to) as loan_book,
        open_engine(settings, "desk_api") as engine,
    ):
        with ScriptedApi(bench.answer_from_thread) as api:
            bench.worker_arguments = _worker_arguments(
                settings, trial, bench.folder, api.url, filings, loan_book
            )
            began = time.monotonic()
            try:
                await bench.start_worker()
                job = await start_job(engine, ProcrastinateQueue(), alice, LOAN_ID, uuid4().hex)
                while True:
                    async with engine.connect() as conn:
                        now = await find_job(conn, job.job_id)
                    if bench.check() or now.state not in ("queued", "running"):
                        break
                    await asyncio.sleep(_LOOKS_EVERY_SECONDS)
                seconds = time.monotonic() - began
                bench.check_everything_landed()
            finally:
                await bench.stop()
        async with engine.connect() as conn:
            kinds = [event.kind for event in await events_after(conn, job.job_id)]
        runs, kills = kinds.count("running"), len(bench.kills)
        if runs != kills + 1:
            raise BenchmarkFault(f"{kills} kills, but {runs} runs: a live worker lost the job.")
        return await _judge(settings, answers, now, bench, seconds)


async def _judge(
    settings: Settings,
    answers: Mapping[str, Answer],
    job: Job,
    bench: "_Bench",
    seconds: float,
) -> JobResult:
    """Straight from the tables, once every worker is gone."""
    async with open_loan_book(settings) as book:
        change_sets = await book.get_change_sets(LOAN_ID)
    async with open_engine(settings, "loanbook_app") as engine:
        log = await check_log(engine)
    wrong, twice = what_is_wrong(change_sets, answers), duplicates(change_sets)
    is_waiting = (job.state, job.waiting_for) == ("waiting_for_person", ("approval",))
    return JobResult(
        reached_approval=is_waiting and not bench.ran_out,
        is_right=not wrong,
        has_no_duplicates=not twice,
        audit_log_is_intact=log.is_intact and log.rows > 0,
        requests=min(bench.requests, bench.trial.budget),
        budget=bench.trial.budget,
        ran_out_of_budget=bench.ran_out,
        kills=tuple(bench.kills),
        summaries=bench.summaries,
        state=job.state,
        problems=(*([job.problem] if job.problem else ()), *wrong, *twice, *log.problems),
        seconds=round(seconds, 1),
    )


def _worker_arguments(
    settings: Settings, trial: Trial, folder: Path, model_url: str, filings: str, loan_book: str
) -> str:
    shared = settings.model_dump(mode="json", exclude=_NOT_FOR_A_WORKER | set(_SECRETS))
    secrets = {name: getattr(settings, name).get_secret_value() for name in _SECRETS}
    own = {
        "filings_url": filings,
        "loanbook_url": loan_book,
        "agent_folder": str(folder / "agent"),
        "worker_heartbeat_seconds": HEARTBEAT_SECONDS,
        "worker_stalled_after_seconds": STALLED_AFTER_SECONDS,
        "step_max_attempts": trial.budget + 1,  # so that it never decides how a job ends
        "skips_checkpoints": trial.skips_checkpoints,
    }
    return json.dumps(
        {
            "model_url": model_url,
            "temporary_folder": str(folder / "tmp"),
            "settings": shared | secrets | own,
        }
    )


@dataclass
class _Armed:
    """A kill that waits for a tool call."""

    request: int
    where: Where
    tool: str  # as the model calls it
    arrives_as: str  # as the server hears it


@dataclass
class _Bench:
    """Counts the requests of one job, and kills its worker where the plan says so."""

    trial: Trial
    script: Script
    folder: Path
    requests: int = 0
    summaries: int = 0
    ran_out: bool = False
    kills: list[Kill] = field(default_factory=list)
    worker_arguments: str = ""
    _worker: Process | None = None
    _reading: list[asyncio.Task[None]] = field(default_factory=list)
    _armed: _Armed | None = None
    _killed_at: float | None = None
    _fault: BenchmarkFault | None = None
    _last_sign: float = field(default_factory=time.monotonic)
    _is_over: bool = False

    def __post_init__(self) -> None:
        self.folder = self.folder.resolve()  # Linux names a process's folder without links
        self._model = ScriptedModel(self.script, looks_up_terms_each_time=True)
        self._loop = asyncio.get_running_loop()
        self._one_at_a_time = asyncio.Lock()

    # --- The model ----------------------------------------------------------------------

    def answer_from_thread(self, request: Request) -> list[Block] | ApiError:
        """For ScriptedApi, which has a thread for each request."""
        return asyncio.run_coroutine_threadsafe(self._answer(request), self._loop).result()

    async def _answer(self, request: Request) -> list[Block] | ApiError:
        async with self._one_at_a_time:
            try:
                return await self._answer_or_kill(request)
            except BenchmarkFault as fault:
                self._fault = self._fault or fault
            except Exception as error:
                self._fault = self._fault or BenchmarkFault(f"The benchmark failed: {error!r}")
            return _NOBODY_HEARS_THIS

    async def _answer_or_kill(self, request: Request) -> list[Block] | ApiError:
        self._last_sign = time.monotonic()
        self.requests += 1
        self._note_resumed()
        if self._armed:
            raise BenchmarkFault(f"The kill at request {self._armed.request} never landed.")
        if self.requests > self.trial.budget:
            self.ran_out = True
            await self._kill()
            return _NOBODY_HEARS_THIS
        self.summaries += asks_for_summary(request)
        blocks = self._model(request)
        tool = next((str(b["name"]) for b in blocks if b["type"] == "tool_use"), None)
        point = self.trial.plan.at(self.requests)
        if point is None:
            return blocks
        where = point.where(tool)
        if where is Where.AT_THE_REQUEST or tool is None:
            await self._kill_and_note(self.requests, where, tool)
            return _NOBODY_HEARS_THIS
        name = _ARRIVES_AS.get(tool, tool.rpartition("__")[2])
        self._armed = _Armed(self.requests, where, tool, name)
        return blocks

    def _note_resumed(self) -> None:
        if self._killed_at is not None:
            seconds = round(time.monotonic() - self._killed_at, 2)
            last = self.kills[-1]
            self.kills[-1] = last.model_copy(update={"seconds_until_next_request": seconds})
            self._killed_at = None

    # --- The servers --------------------------------------------------------------------

    def listen_to(self, app: ASGIApp) -> ASGIApp:
        """Put in front of a server. It changes nothing but the call that is to be cut off."""

        async def listening(scope: Scope, receive: Receive, send: Send) -> None:
            armed = self._armed
            if scope["type"] != "http" or scope["method"] != "POST" or armed is None:
                await app(scope, receive, send)
                return
            body = await _whole_body(receive)
            if _called_tool(body) != armed.arrives_as:
                await app(scope, _again(body, receive), send)
                return
            self._armed = None
            try:
                if armed.where is Where.AFTER_THE_WRITE:
                    await self._do_but_dont_answer(app, scope, _again(body, receive), armed)
                await self._kill_and_note(armed.request, armed.where, armed.tool)
            except BenchmarkFault as fault:
                self._fault = self._fault or fault
            # Whoever asked is dead. The server still has to end its side of it.
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        return listening

    async def _do_but_dont_answer(
        self, app: ASGIApp, scope: Scope, receive: Receive, armed: _Armed
    ) -> None:
        held: list[Message] = []

        async def hold(message: Message) -> None:
            held.append(message)

        await app(scope, receive, hold)
        said = b"".join(m.get("body", b"") for m in held if m["type"] == "http.response.body")
        status = next(m["status"] for m in held if m["type"] == "http.response.start")
        if status != 200 or b'"isError":true' in said or b'"result"' not in said:
            raise BenchmarkFault(
                f"{armed.tool} at request {armed.request} wrote nothing ({status}): {said[:300]!r}"
            )

    # --- The workers --------------------------------------------------------------------

    async def start_worker(self) -> None:
        if self._is_over:
            return
        for name in ("agent", "tmp"):
            (self.folder / name).mkdir(parents=True, exist_ok=True)
        self._worker = await asyncio.create_subprocess_exec(
            *_ENDS_WITH_US,
            *(sys.executable, "-m", "benchmarks.worker_process", self.worker_arguments),
            cwd=ROOT,
            stdout=PIPE,
            stderr=STDOUT,
        )
        self._reading.append(asyncio.create_task(self._keep_log(self._worker)))
        if self._is_over:  # since a moment ago
            self._worker.kill()

    async def _keep_log(self, worker: Process) -> None:
        assert worker.stdout is not None
        with (self.folder / "workers.log").open("ab") as log:
            log.write(f"--- worker {worker.pid}\n".encode())
            async for line in worker.stdout:
                log.write(line)

    async def _kill_and_note(self, request: int, where: Where, tool: str | None) -> None:
        await self._kill()
        kill = Kill(request=request, where=where, tool=tool, seconds_until_next_request=None)
        self.kills.append(kill)
        self._killed_at = self._last_sign = time.monotonic()
        await self.start_worker()  # as whoever looks after the workers would

    async def _kill(self) -> None:
        """SIGKILL, and then wait until nothing of it is left."""
        worker = self._worker
        if worker is None or worker.returncode is not None:
            raise BenchmarkFault("There was no worker to kill. Its log says why it had stopped.")
        worker.kill()
        try:
            async with asyncio.timeout(_KILL_LANDS_WITHIN_SECONDS):
                await worker.wait()
                while self._agents():  # noqa: ASYNC110 (Linux doesn't tell)
                    await asyncio.sleep(0.01)
        except TimeoutError:
            raise BenchmarkFault(f"Worker {worker.pid} or its agent outlived the kill.") from None
        if worker.returncode != -signal.SIGKILL:
            raise BenchmarkFault(f"The worker had ended by itself ({worker.returncode}).")

    def _agents(self) -> Sequence[int]:
        """The Claude Code processes of this job's workers. They run in its own folder."""
        found: list[int] = []
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):  # it ended in the meantime, or is a zombie
                if (process / "cwd").readlink() == self.folder / "agent":
                    found.append(int(process.name))
        return found

    # --- The end ------------------------------------------------------------------------

    def check(self) -> bool:
        """Is the job over for the benchmark? Raises BenchmarkFault."""
        if self._fault:
            raise self._fault
        silent_for = time.monotonic() - self._last_sign
        if silent_for > NOTHING_HAPPENED_FOR_SECONDS:
            raise BenchmarkFault(f"Nothing has happened for {silent_for:.0f} seconds.")
        return self.ran_out

    def check_everything_landed(self) -> None:
        self.check()
        if self._armed:
            raise BenchmarkFault(f"The kill at request {self._armed.request} never landed.")

    async def stop(self) -> None:
        self._is_over = True  # a kill that is under way starts no new worker now
        if self._worker and self._worker.returncode is None:
            self._worker.kill()
            await self._worker.wait()
        await asyncio.gather(*self._reading, return_exceptions=True)


_NOBODY_HEARS_THIS = ApiError(503, "overloaded_error", "This worker was killed.")


async def _whole_body(receive: Receive) -> bytes:
    body = bytearray()
    while True:
        message = await receive()
        body.extend(message.get("body", b""))
        if message["type"] == "http.disconnect" or not message.get("more_body", False):
            return bytes(body)


def _again(body: bytes, receive: Receive) -> Receive:
    """The same request once more, for the server itself."""
    is_given = False

    async def give() -> Message:
        nonlocal is_given
        if is_given:
            return await receive()
        is_given = True
        return {"type": "http.request", "body": body, "more_body": False}

    return give


def _called_tool(body: bytes) -> str | None:
    try:
        sent: Any = json.loads(body)
    except ValueError:
        return None
    for each in sent if isinstance(sent, list) else [sent]:
        if isinstance(each, dict) and each.get("method") == "tools/call":
            return str(each.get("params", {}).get("name"))
    return None
