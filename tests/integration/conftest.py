"""A real Postgres 18 in Docker, and a fresh database for every test.

Adapted from github.com/seanreed1111/idempotent-ingestion-pipeline (MIT) at
69ec9a11e498be956173ec09cabaff0d572ff758,
tests/integration/conftest.py. Changed: each test gets its own copy of a migrated database
instead of emptied tables, because the audit log refuses to be emptied.
"""

import asyncio
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.community.postgres import PostgresContainer

from loan_desk.agent.options import ServerUrls
from loan_desk.agent.scripted import read_script
from loan_desk.clock import SystemClock
from loan_desk.db import migrate, open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.filings.store import PostgresFilingStore
from loan_desk.loanbook.models import ChangeSet, Decision, DecisionResult, LineDecision
from loan_desk.loanbook.seed import seed_loan
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.mcp_servers.serving import serve_filings, serve_loan_book
from loan_desk.settings import Settings
from tests.direct_agent import DirectAgent, go_through
from tests.support import ALICE, DANA, LOAN, TINY_LOAN_SCRIPT, tiny_loan
from tests.support.fake_keycloak import SECRETS, fake_keycloak

IMAGE = "postgres:18.7"  # the same as compose.yaml
TEMPLATE = "desk_template"


def _connect(settings: Settings, database: str) -> psycopg.Connection:
    assert settings.owner_db_password is not None
    return psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user="desk_owner",
        password=settings.owner_db_password.get_secret_value(),
        dbname=database,
        autocommit=True,
    )


@pytest.fixture(scope="session")
def template() -> Generator[Settings]:
    """The server's settings, with a migrated database to copy."""
    with PostgresContainer(
        IMAGE, username="desk_owner", password="owner-FAKEFAKEFAKE", dbname=TEMPLATE
    ) as postgres:
        settings = Settings.model_validate(
            {
                "db_host": postgres.get_container_host_ip(),
                "db_port": int(postgres.get_exposed_port(5432)),
                "db_name": TEMPLATE,
                "owner_db_password": "owner-FAKEFAKEFAKE",
                "loanbook_db_password": "loanbook-FAKEFAKEFAKE",
                "filings_db_password": "filings-FAKEFAKEFAKE",
                "api_db_password": "api-FAKEFAKEFAKE",
                "worker_db_password": "worker-FAKEFAKEFAKE",
                "keycloak_port": fake_keycloak().port,
                "agent_client_secret": SECRETS["desk-agent"],
                "web_client_secret": SECRETS["desk-web"],
                "agent_tokens_key": "agent-tokens-key-FAKEFAKEFAKE-for-tests",
                "web_tokens_key": "web-tokens-key-FAKEFAKEFAKE-for-tests",
            }
        )
        asyncio.run(migrate(settings))
        yield settings


@pytest.fixture
def settings(template: Settings) -> Generator[Settings]:
    """Settings for a fresh, migrated, empty database."""
    name = f"desk_test_{uuid4().hex[:12]}"
    with _connect(template, "postgres") as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(TEMPLATE)
            )
        )
    yield template.model_copy(update={"db_name": name})
    with _connect(template, "postgres") as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
async def owner(settings: Settings) -> AsyncGenerator[AsyncEngine]:
    async with open_engine(settings, "desk_owner") as engine:
        yield engine


class Desk:
    """The tiny loan and its filings, with the loan book and the scripted agent on it."""

    def __init__(self, settings: Settings, app: AsyncEngine, owner: AsyncEngine) -> None:
        self.settings = settings
        self.app = app
        self.owner = owner
        self.job_id = uuid4()
        self.filings = PostgresFilingStore(app)
        self.loan_book = PostgresLoanBook(app, self.filings, SystemClock())
        self.agent = DirectAgent(read_script(TINY_LOAN_SCRIPT), self.loan_book)

    async def run_agent(self) -> list[ChangeSet]:
        return list(
            await go_through(self.agent, self.loan_book, self.filings, ALICE, self.job_id, LOAN)
        )

    async def decide(self, change_set: ChangeSet, *lines: LineDecision) -> DecisionResult:
        """Dana decides. With no lines given, approves everything."""
        return await self.loan_book.decide_change_set(DANA, decision_on(change_set, *lines))

    async def settle(self, document_id: str) -> None:
        """Another job finds that this filing changes nothing."""
        await self.loan_book.submit_change_set(
            ALICE, uuid4(), LOAN, document_id, has_no_changes=True
        )

    async def rows(self, query: str, **values: object) -> Sequence[Mapping[str, Any]]:
        """Read as the owner, straight from the tables."""
        async with self.owner.connect() as conn:
            return (await conn.execute(text(query), values)).mappings().all()

    async def count(self, table: str) -> int:
        (row,) = await self.rows(f"SELECT count(*) AS n FROM {table}")
        return row["n"]


def decision_on(change_set: ChangeSet, *lines: LineDecision) -> Decision:
    assert change_set.payload_sha256 is not None
    return Decision(
        change_set_id=change_set.change_set_id,
        payload_sha256=change_set.payload_sha256,
        lines=lines
        or tuple(LineDecision(change_id=x.change_id, is_approved=True) for x in change_set.lines),
    )


@pytest.fixture
async def desk(settings: Settings, owner: AsyncEngine) -> AsyncGenerator[Desk]:
    await seed_loan(owner, tiny_loan())
    await load_filings(owner, LOAN, read_filings(tiny_loan()))
    async with open_engine(settings, "loanbook_app") as app:
        yield Desk(settings, app, owner)


@pytest.fixture
async def servers(desk: Desk) -> AsyncGenerator[ServerUrls]:
    """Both MCP servers over HTTP, on the test's database."""
    async with (
        serve_filings(desk.settings) as filings,
        serve_loan_book(desk.settings) as loan_book,
    ):
        yield ServerUrls(filings=filings, loan_book=loan_book)
