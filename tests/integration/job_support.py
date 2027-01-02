"""For the tests of the job service: the API and a worker on a test's own database."""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx2
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.agent.scripted import Script
from loan_desk.api.app import create_app, open_desk
from loan_desk.api.desk import Approvals
from loan_desk.api.session import CSRF_HEADER, SESSION_COOKIE, Session
from loan_desk.auth.scopes import ServerName
from loan_desk.clock import SystemClock
from loan_desk.db import database_url, open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.jobs.filing_loop import Routing
from loan_desk.jobs.queue import ProcrastinateQueue, work
from loan_desk.jobs.reconciler import Reconciler
from loan_desk.jobs.spend import SpendLimits
from loan_desk.jobs.worker import JobWorker
from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.models import Actor, ChangeSet
from loan_desk.loanbook.seed import seed_loan
from loan_desk.ports import (
    AgentRunner,
    JobBook,
    JobFilings,
    JobQueue,
    RoleMissing,
    Token,
    TokenSource,
)
from tests.direct_agent import DirectAgent
from tests.integration.conftest import Desk
from tests.support import LOAN, both_scripts, ferry_loan, tiny_loan
from tests.support.fake_keycloak import PEOPLE
from tests.support.tokens import sign_ins

NEVER_REACHED = SpendLimits(
    Decimal(5), Decimal(20), Decimal(60), 1, model_source="scripted", clock=SystemClock()
)


async def _always(_: Session) -> bool:
    return True


class _Role:
    """Says what Keycloak would say about somebody who wants to approve."""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def token(self, server: ServerName, **_: object) -> Token:
        if "approver" not in _roles(self._session.name):
            raise RoleMissing(f"{self._session.name} can't approve.")
        return Token(SecretStr("FAKEFAKEFAKE"), self._session.person, self._session.expires_at)

    def drop(self, server: ServerName, token: Token) -> None:
        pass


def _sign_in_of(person: Actor) -> TokenSource:
    """What the real one says too: the agent can't propose for somebody who isn't an analyst."""
    return sign_ins(person) if "analyst" in _roles(person.name) else _NoAnalyst(person)


class _NoAnalyst:
    def __init__(self, person: Actor) -> None:
        self._person = person

    async def token(self, server: ServerName, **_: object) -> Token:
        raise RoleMissing(f"{self._person.name} can't have loanbook:propose: role analyst.")

    def drop(self, server: ServerName, token: Token) -> None:
        pass


def _roles(name: str) -> set[str]:
    return PEOPLE[name.casefold()][2]


class JobDesk:
    """The API as one person uses it, and a worker that runs when a test says so."""

    def __init__(self, desk: Desk, api_engine: AsyncEngine, worker_engine: AsyncEngine) -> None:
        self.desk = desk
        self.queue: JobQueue = ProcrastinateQueue()
        self.limits = NEVER_REACHED
        self.max_attempts = 5
        self.skips_checkpoints = False
        self.routing = Routing()
        self.agent: AgentRunner = desk.agent
        self.book: JobBook = desk.loan_book
        self.filings: JobFilings = desk.filings
        self.api_engine = api_engine
        self.worker_engine = worker_engine
        self._cookies: dict[str, str] = {}

    def counting_every_model(self, **changes: Any) -> None:
        """Have the scripted model count towards the limits, as only Claude does otherwise."""
        self.limits = replace(NEVER_REACHED, counted_sources=("scripted",), **changes)

    async def request(
        self, method: str, path: str, *, person: str = "Alice", **options: Any
    ) -> httpx2.Response:
        """In a browser session of this person."""
        desk = replace(
            open_desk(self.desk.settings, self.api_engine),
            queue=self.queue,
            limits=self.limits,
            filings=lambda _: self.desk.filings,
            agent_sign_ins=_sign_in_of,
            is_still_known=_always,  # these sessions don't come from Keycloak
            approvals=self._approvals,
        )
        if person not in self._cookies:
            subject = f"id-of-{person.casefold()}"
            actor = Actor(subject=subject, name=person, client_id="desk-web")
            ends = dt.datetime.now(dt.UTC) + dt.timedelta(hours=8)
            self._cookies[person], _ = await desk.sessions.begin(actor, ends)
        cookie = self._cookies[person]
        options["headers"] = {
            "Cookie": f"{SESSION_COOKIE}={cookie}",
            CSRF_HEADER: desk.sessions.csrf_token(cookie),
            **options.get("headers", {}),
        }
        app = create_app(desk, issuer=self.desk.settings.sign_in_issuer)
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.request(method, path, **options)

    def _approvals(self, session: Session) -> Approvals:
        """The loan book without a server in between."""
        return Approvals(self.desk.loan_book, self.desk.loan_book, _Role(session))

    async def decide(
        self, change_set: ChangeSet, *rejected: int, person: str = "Bob", reason: str = "No."
    ) -> httpx2.Response:
        """In the API. Approves every line but those with these numbers."""
        lines = [
            {"change_id": str(line.change_id), "is_approved": False, "reject_reason": reason}
            if number in rejected
            else {
                "change_id": str(line.change_id),
                "is_approved": True,
                "effective_from": "2026-08-15" if line.is_conditional else None,
            }
            for number, line in enumerate(change_set.lines)
        ]
        return await self.request(
            "POST",
            f"/change-sets/{change_set.change_set_id}/decision",
            person=person,
            json={"payload_sha256": change_set.payload_sha256, "lines": lines},
        )

    async def latest(self, document_id: str, loan_id: str = LOAN) -> ChangeSet:
        """The newest proposal for a filing that wasn't withdrawn."""
        *_, newest = [
            s
            for s in await self.desk.loan_book.get_change_sets(loan_id)
            if s.document_id == document_id and s.status != "withdrawn"
        ]
        return newest

    async def start(self, key: str | None = None, loan_id: str = LOAN) -> httpx2.Response:
        return await self.request(
            "POST",
            "/jobs",
            json={"loan_id": loan_id},
            headers={"Idempotency-Key": key or uuid4().hex},
        )

    async def started(self, loan_id: str = LOAN) -> str:
        """The address of a new job."""
        response = await self.start(loan_id=loan_id)
        assert response.status_code == 202, response.text
        return response.headers["Location"]

    async def post(self, path: str, **options: Any) -> httpx2.Response:
        return await self.request("POST", path, **options)

    async def get(self, path: str) -> Any:
        response = await self.request("GET", path)
        assert response.status_code == 200, response.text
        return response.json()

    async def kinds(self, job: str) -> list[str]:
        return [event["kind"] for event in (await self.get(f"{job}/events"))["events"]]

    def worker(self) -> JobWorker:
        return JobWorker(
            self.worker_engine,
            self.queue,
            self.agent,
            lambda _: self.book,
            lambda _: self.filings,
            self.limits,
            max_attempts=self.max_attempts,
            skips_checkpoints=self.skips_checkpoints,
            routing=self.routing,
        )

    async def work(self, *, waits: bool = False) -> None:
        """Do everything that is in the queue, and with ``waits``, everything that gets there."""
        worker = self.worker()
        await work(
            database_url(self.desk.settings, "desk_worker"),
            run=worker.run,
            withdraw=worker.withdraw,
            waits=waits,
            heartbeat_seconds=600,  # only when it starts, so a test can make it look silent
        )

    @asynccontextmanager
    async def working(self) -> AsyncGenerator[asyncio.Task[None]]:
        """A worker that goes on until the end of the block."""
        task = asyncio.create_task(self.work(waits=True))
        try:
            yield task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def until(self, job: str, *states: str, seconds: float = 40) -> Any:
        async with asyncio.timeout(seconds):
            while (now := await self.get(job))["state"] not in states:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
        return now

    def reconciler(self) -> Reconciler:
        return Reconciler(self.worker_engine, self.queue, silent_after=60, every=30)

    async def silence(self) -> None:
        """Every worker so far looks as if it had been killed ten minutes ago."""
        async with self.desk.owner.begin() as conn:
            await conn.exec_driver_sql(
                "UPDATE desk.procrastinate_workers "
                "SET last_heartbeat = now() - interval '10 minutes'"
            )

    async def queued(self) -> list[tuple[str, UUID]]:
        rows = await self.desk.rows(
            "SELECT task_name, args ->> 'job_id' AS job_id FROM desk.procrastinate_jobs "
            "WHERE status = 'todo' ORDER BY id"
        )
        return [(row["task_name"], UUID(row["job_id"])) for row in rows]

    async def add_loan(self, loan_id: str) -> None:
        """Another loan, with the same filings."""
        tiny = tiny_loan()
        loan = tiny.loan.model_copy(update={"loan_id": loan_id})
        other = tiny.model_copy(update={"loan": loan})
        await seed_loan(self.desk.owner, other)
        await load_filings(self.desk.owner, loan_id, read_filings(other))

    async def add_ferry_loan(self, loan_file: LoanFile | None = None) -> None:
        """The loan with a question in it, and an agent that can do both loans. Safe to repeat."""
        loan_file = loan_file or ferry_loan()
        await seed_loan(self.desk.owner, loan_file)
        await load_filings(self.desk.owner, loan_file.loan.loan_id, read_filings(loan_file))
        self.agent = DirectAgent(
            Script(filings=tuple(f for script in both_scripts() for f in script.filings)),
            self.desk.loan_book,
        )

    async def questions(self, state: str | None = "open", person: str = "Alice") -> list[Any]:
        """Newest first."""
        found = await self.request(
            "GET", "/forms", person=person, params={"state": state} if state else {}
        )
        assert found.status_code == 200, found.text
        return found.json()

    async def answer(
        self, form_id: str, choice: str, note: str | None = None, *, person: str = "Alice"
    ) -> httpx2.Response:
        return await self.request(
            "POST",
            f"/forms/{form_id}/answer",
            person=person,
            json={"choice": choice, "note": note},
        )

    async def proposals(self) -> list[str]:
        """The status of every change set, in filing order."""
        return [s.status for s in await self.desk.loan_book.get_change_sets(LOAN)]


@asynccontextmanager
async def open_job_desk(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with (
        open_engine(desk.settings, "desk_api") as api_engine,
        open_engine(desk.settings, "desk_worker") as worker_engine,
    ):
        yield JobDesk(desk, api_engine, worker_engine)
