"""A database from phase 4, with a job that waits for a person, goes on after the upgrade."""

from collections.abc import Generator
from uuid import uuid4

import pytest
from alembic import command
from psycopg import sql

from loan_desk.db import _alembic_config, database_url, migrate, open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.loanbook.seed import seed_loan
from loan_desk.settings import Settings
from tests.integration.conftest import Desk, _connect
from tests.integration.job_support import open_job_desk
from tests.support import LOAN, tiny_loan

pytestmark = pytest.mark.integration


@pytest.fixture
def phase_4(template: Settings) -> Generator[Settings]:
    """An empty database, as version 0004 left it."""
    name = f"desk_test_{uuid4().hex[:12]}"
    with _connect(template, "postgres") as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    settings = template.model_copy(update={"db_name": name})
    command.upgrade(_alembic_config(database_url(settings, "desk_owner")), "0004")
    yield settings
    with _connect(template, "postgres") as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


OLD_JOB = """
INSERT INTO desk.jobs (job_id, loan_id, started_by, started_by_name, idempotency_key, state,
                       waiting_for, attempts, lease_epoch)
VALUES (%(job)s, 'tiny-loan', 'typed:alice', 'Alice', 'old', 'waiting_for_person',
        '{approval}', 1, 1);
"""
OLD_EVENT = """
INSERT INTO desk.job_events (job_id, event_no, kind, details)
VALUES (%(job)s, %(number)s, 'filing_submitted',
        jsonb_build_object('document_id', %(filing)s::text, 'changes', %(changes)s::int,
                           'change_set_id', %(set)s::text))
"""


async def test_a_job_from_before_keeps_what_it_has_done(phase_4: Settings) -> None:
    job, again = uuid4(), uuid4()
    with _connect(phase_4, phase_4.db_name) as owner:
        owner.execute(OLD_JOB, {"job": job})
        for number, (filing, changes, change_set) in enumerate(
            (
                ("credit-agreement", 9, uuid4()),
                ("credit-agreement", 3, again),  # resumed once, and so gone through twice
                ("amendment-1", 2, uuid4()),
            )
        ):
            owner.execute(
                OLD_EVENT,
                {
                    "job": job,
                    "number": number + 1,
                    "filing": filing,
                    "changes": changes,
                    "set": str(change_set),
                },
            )
    await migrate(phase_4)
    async with open_engine(phase_4, "desk_owner") as owner:
        await seed_loan(owner, tiny_loan())
        await load_filings(owner, LOAN, read_filings(tiny_loan()))
        async with (
            open_engine(phase_4, "loanbook_app") as app,
            open_job_desk(Desk(phase_4, app, owner)) as jobs,
        ):
            shown = await jobs.get(f"/jobs/{job}")
            assert [
                (f["document_id"], f["state"], f["attempts"], f["changes"])
                for f in shown["filings"]
            ] == [("credit-agreement", "submitted", 1, 3), ("amendment-1", "submitted", 1, 2)]
            (step,) = await jobs.desk.rows(
                "SELECT change_set_id FROM desk.job_steps WHERE document_id = 'credit-agreement'"
            )
            assert step["change_set_id"] == again
            # Its proposals aren't in this loan book, so a new run makes them all again.
            assert (await jobs.post(f"/jobs/{job}/resume")).status_code == 202
            await jobs.work()
            now = await jobs.get(f"/jobs/{job}")
            assert now["waiting_for"] == ["approval"]
            assert [f["changes"] for f in now["filings"]] == [3, 2, 3]
