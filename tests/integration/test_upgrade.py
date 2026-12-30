"""A database from phase 4, with jobs from before anybody could sign in, after the upgrade."""

from collections.abc import Generator
from uuid import UUID, uuid4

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


def _to_phase_6(settings: Settings, *runs: tuple[UUID, str]) -> None:
    """The loan book was told of these runs, each with a real sign-in."""
    command.upgrade(_alembic_config(database_url(settings, "desk_owner")), "0005")
    with _connect(settings, settings.db_name) as owner:
        for run in runs:
            owner.execute(A_RUN_WITH_A_SIGN_IN, run)


OLD_JOB = """
INSERT INTO desk.jobs (job_id, loan_id, started_by, started_by_name, idempotency_key, state,
                       waiting_for, attempts, lease_epoch)
VALUES (%(job)s, %(loan)s, 'typed:alice', 'Alice', %(loan)s, %(state)s, %(waiting_for)s, 1, 1);
"""
WAITS = {"loan": LOAN, "state": "waiting_for_person", "waiting_for": ["approval"]}
# In phase 6 the job API still took a name from its settings, but the agent had a real sign-in.
A_RUN_WITH_A_SIGN_IN = """
INSERT INTO loanbook.job_epochs (job_id, started_by, epoch) VALUES (%s, %s, 1)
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
        owner.execute(OLD_JOB, {"job": job, **WAITS})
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
    _to_phase_6(phase_4, (job, "id-of-alice"))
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


async def test_a_job_of_a_typed_name_is_over(phase_4: Settings) -> None:
    """Nobody can sign in as one. Left open, such a job would keep its loan busy for good."""
    waiting, queued, done, two_people = (uuid4() for _ in range(4))
    with _connect(phase_4, phase_4.db_name) as owner:
        owner.execute(OLD_JOB, {"job": waiting, **WAITS})
        for job, loan, state in (
            (queued, "second-loan", "queued"),
            (done, "third-loan", "succeeded"),
            (two_people, "fourth-loan", "queued"),
        ):
            owner.execute(OLD_JOB, {"job": job, "loan": loan, "state": state, "waiting_for": []})
    _to_phase_6(phase_4, (two_people, "id-of-alice"), (two_people, "id-of-zoe"))
    await migrate(phase_4)
    async with open_engine(phase_4, "desk_owner") as owner:
        await seed_loan(owner, tiny_loan())
        await load_filings(owner, LOAN, read_filings(tiny_loan()))
        async with (
            open_engine(phase_4, "loanbook_app") as app,
            open_job_desk(Desk(phase_4, app, owner)) as jobs,
        ):
            (kept,) = await jobs.desk.rows("SELECT job_id FROM desk.jobs WHERE state = 'succeeded'")
            assert kept["job_id"] == done
            for job in (waiting, queued, two_people):
                shown = await jobs.get(f"/jobs/{job}")
                assert (shown["state"], shown["waiting_for"]) == ("cancelled", [])
                (event,) = (await jobs.get(f"/jobs/{job}/events"))["events"]
                assert event["kind"] == "cancelled"
                assert "typed name" in event["details"]["reason"]
            await jobs.started()  # the loan is free again
