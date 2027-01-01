"""Database connections and migrations.

One Postgres, one role per job it has to do. ``desk_owner`` creates the tables and seeds loans.
``loanbook_app`` and ``filings_app`` are the roles of the two MCP servers, ``desk_api`` and
``desk_worker`` those of the job service. The roles are made in ``0001_loan_book.py``, under
``migrations/versions``, and what each may touch is in the migration that adds the table.

The migration helpers are adapted from github.com/seanreed1111/idempotent-ingestion-pipeline
(MIT) at 69ec9a11e498be956173ec09cabaff0d572ff758, src/ingest/db.py.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from loan_desk.settings import Settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
ServiceRole = Literal["loanbook_app", "filings_app", "desk_api", "desk_worker"]
Role = Literal["desk_owner", ServiceRole]
SERVICE_ROLES: tuple[ServiceRole, ...] = (
    "loanbook_app",
    "filings_app",
    "desk_api",
    "desk_worker",
)
# The job queue is procrastinate's. Its tables live in the desk schema, and its SQL doesn't say so.
# A program that is paused in the middle of a transaction holds its locks, and nobody could cancel
# or recover its job. So Postgres ends such a transaction after a while. The timeout for idle
# transactions isn't enough: it doesn't run between two parts of a batch.
_FOR_JOBS = "-c search_path=desk -c transaction_timeout=15s"
# The two servers share one lock, the audit log's, so one that is paused would hold up the other.
_FOR_SERVERS = "-c transaction_timeout=15s"
CONNECTION_OPTIONS: dict[Role, str] = {
    "desk_api": _FOR_JOBS,
    "desk_worker": _FOR_JOBS,
    "filings_app": _FOR_SERVERS,
    "loanbook_app": _FOR_SERVERS,
}


class MissingPassword(Exception):
    """A command needs a database password that isn't set."""


def _password(settings: Settings, role: Role) -> str:
    secrets: dict[Role, tuple[str, SecretStr | None]] = {
        "desk_owner": ("DESK_OWNER_DB_PASSWORD", settings.owner_db_password),
        "loanbook_app": ("DESK_LOANBOOK_DB_PASSWORD", settings.loanbook_db_password),
        "filings_app": ("DESK_FILINGS_DB_PASSWORD", settings.filings_db_password),
        "desk_api": ("DESK_API_DB_PASSWORD", settings.api_db_password),
        "desk_worker": ("DESK_WORKER_DB_PASSWORD", settings.worker_db_password),
    }
    name, secret = secrets[role]
    if secret is None or not secret.get_secret_value():
        raise MissingPassword(
            f"{name} is not set. Copy .env.example to .env, or add this line from it."
        )
    return secret.get_secret_value()


def database_url(settings: Settings, role: Role) -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=role,
        password=_password(settings, role),
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )


@asynccontextmanager
async def open_engine(settings: Settings, role: Role) -> AsyncGenerator[AsyncEngine]:
    options = {"options": CONNECTION_OPTIONS[role]} if role in CONNECTION_OPTIONS else {}
    engine = create_async_engine(
        database_url(settings, role), pool_pre_ping=True, connect_args=options
    )
    try:
        yield engine
    finally:
        await engine.dispose()


def _alembic_config(url: URL) -> Config:
    """Alembic's config, built in code. The URL goes in as an object, so nothing prints it."""
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["url"] = url
    return config


def _set_password(owner: URL, role: ServiceRole, password: str) -> None:
    """Give a service role its password. Only a salted hash of it is sent, so it can't be logged."""
    with psycopg.connect(
        host=owner.host,
        port=owner.port,
        dbname=owner.database,
        user=owner.username,
        password=str(owner.password),
    ) as connection:
        hashed = connection.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        )
        connection.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(hashed.decode())
            )
        )


async def migrate(settings: Settings) -> None:
    """Apply every migration, then set the service roles' passwords. Safe to repeat."""
    owner = database_url(settings, "desk_owner")
    passwords = {role: _password(settings, role) for role in SERVICE_ROLES}
    await asyncio.to_thread(command.upgrade, _alembic_config(owner), "head")
    for role, password in passwords.items():
        await asyncio.to_thread(_set_password, owner, role, password)
