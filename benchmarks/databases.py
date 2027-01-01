"""A Postgres of the benchmark's own, with a new database for every job.

It runs in Docker and is gone when the benchmark ends. Nothing touches the database of the Compose
stack. Each job's database is a copy of one that has the tables and the loan in it already.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from testcontainers.community.postgres import PostgresContainer

from benchmarks.fictional_loan import LOAN_ID, read_loan
from loan_desk.db import migrate, open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.loanbook.seed import seed_loan
from loan_desk.settings import Settings
from tests.support.fake_keycloak import SECRETS, fake_keycloak

IMAGE = "postgres:18.7"  # the same as compose.yaml
TEMPLATE = "desk_template"
CONNECTIONS = 400  # a job needs about 20


class Databases:
    def __init__(self, template: Settings) -> None:
        self._template = template
        self._one_at_a_time = asyncio.Lock()  # a template can only be copied by one at once

    @asynccontextmanager
    async def new(self) -> AsyncGenerator[Settings]:
        name = sql.Identifier(database := f"desk_job_{uuid4().hex[:12]}")
        async with self._one_at_a_time:
            await self._run(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(name, sql.Identifier(TEMPLATE))
            )
        try:
            yield self._template.model_copy(update={"db_name": database})
        finally:
            await self._run(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))

    async def _run(self, command: sql.Composed) -> None:
        assert self._template.owner_db_password is not None
        async with await psycopg.AsyncConnection.connect(
            host=self._template.db_host,
            port=self._template.db_port,
            user="desk_owner",
            password=self._template.owner_db_password.get_secret_value(),
            dbname="postgres",
            autocommit=True,
        ) as admin:
            await admin.execute(command)


@asynccontextmanager
async def open_databases() -> AsyncGenerator[Databases]:
    """People sign in at a stand-in for Keycloak, as in the tests. Everything else is as it is
    shipped."""
    container = PostgresContainer(
        IMAGE, username="desk_owner", password="owner-FAKEFAKEFAKE", dbname=TEMPLATE
    ).with_command(f"postgres -c max_connections={CONNECTIONS}")
    postgres = await asyncio.to_thread(container.start)
    try:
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
                "agent_tokens_key": "agent-tokens-key-FAKEFAKEFAKE-for-the-benchmark",
                "web_tokens_key": "web-tokens-key-FAKEFAKEFAKE-for-the-benchmark",
            }
        )
        await migrate(settings)
        loan = read_loan()
        async with open_engine(settings, "desk_owner") as owner:
            await seed_loan(owner, loan)
            await load_filings(owner, LOAN_ID, read_filings(loan))
        yield Databases(settings)
    finally:
        await asyncio.to_thread(container.stop)
