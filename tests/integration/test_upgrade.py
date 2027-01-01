"""Databases from earlier phases, after the upgrade: from phase 4, with jobs from before anybody
could sign in, and from phase 7, with proposals from before they ran out.
"""

import datetime as dt
import importlib
from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID, uuid4

import pytest
from alembic import command
from psycopg import sql

from loan_desk.db import _alembic_config, database_url, migrate, open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.loanbook.models import LineDecision
from loan_desk.loanbook.seed import seed_loan
from loan_desk.settings import Settings
from tests.integration.conftest import Desk, _connect, decision_on
from tests.integration.job_support import open_job_desk
from tests.support import FERRY, LOAN, tiny_loan

pytestmark = pytest.mark.integration


@pytest.fixture
def phase_4(template: Settings) -> Generator[Settings]:
    """An empty database, as version 0004 left it."""
    with _old_database(template, "0004") as settings:
        yield settings


@pytest.fixture
def phase_7(template: Settings) -> Generator[Settings]:
    with _old_database(template, "0006") as settings:
        yield settings


@contextmanager
def _old_database(template: Settings, version: str) -> Generator[Settings]:
    name = f"desk_test_{uuid4().hex[:12]}"
    with _connect(template, "postgres") as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    settings = template.model_copy(update={"db_name": name})
    command.upgrade(_alembic_config(database_url(settings, "desk_owner")), version)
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
            # It waited for an approver, who has nothing to approve, so it goes on by itself.
            assert shown["state"] == "queued"
            await jobs.reconciler().reconcile()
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


# --- From phase 7 -----------------------------------------------------------------------

JOB_OF_ALICE = OLD_JOB.replace("'typed:alice'", "'id-of-alice'")
LOAN_BOOK = (
    *("loans", "facilities", "term_definitions", "change_sets", "proposed_facilities"),
    *("proposed_changes", "term_versions"),
)


def _copy_loan_book(now: Settings, old: Settings) -> None:
    """Into tables that don't have the new columns yet, and without what only the new rules do."""
    with _connect(now, now.db_name) as source, _connect(old, old.db_name) as target:
        target.execute("SET session_replication_role = replica")  # no triggers
        for table in LOAN_BOOK:
            rows = target.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'loanbook'"
                " AND table_name = %s AND is_generated = 'NEVER' ORDER BY ordinal_position",
                (table,),
            )
            columns = sql.SQL(", ").join(sql.Identifier(row[0]) for row in rows)
            name = sql.Identifier("loanbook", table)
            with (
                source.cursor().copy(
                    sql.SQL("COPY (SELECT {} FROM {}) TO STDOUT").format(columns, name)
                ) as read,
                target.cursor().copy(
                    sql.SQL("COPY {} ({}) FROM STDIN").format(name, columns)
                ) as write,
            ):
                for block in read:
                    write.write(block)
        target.execute("UPDATE loanbook.change_sets SET redo_status = 'none', expires_at = NULL")
        target.execute(
            "UPDATE loanbook.proposed_changes SET status = 'pending' WHERE status = 'stale'"
        )


async def test_a_job_from_phase_8_can_ask_after_the_upgrade(template: Settings) -> None:
    """One that waits for an approver stays as it is. One that is resumed can ask from then on."""
    job = uuid4()
    with _old_database(template, "0007") as settings:
        with _connect(settings, settings.db_name) as owner:
            owner.execute(JOB_OF_ALICE, {"job": job, **WAITS, "loan": FERRY})
            owner.execute(
                "INSERT INTO desk.job_events (job_id, event_no, kind, details) "
                "VALUES (%s, 1, 'waiting_for_person', '{}')",
                (job,),
            )
        await migrate(settings)
        async with (
            open_engine(settings, "desk_owner") as owner,
            open_engine(settings, "loanbook_app") as app,
            open_job_desk(Desk(settings, app, owner)) as jobs,
        ):
            await jobs.add_ferry_loan()
            now = await jobs.get(f"/jobs/{job}")
            assert (now["waiting_for"], now["open_questions"]) == (["approval"], [])
            assert (await jobs.post(f"/jobs/{job}/resume")).status_code == 202
            await jobs.work()
            (question,) = await jobs.questions()
            assert question["job_id"] == str(job)


@pytest.mark.parametrize("had_decided", ["nothing", "no to a whole filing", "everything"])
async def test_proposals_from_before_they_ran_out(
    desk: Desk, phase_7: Settings, had_decided: str
) -> None:
    agreement, first, second = await desk.run_agent()
    if had_decided == "no to a whole filing":
        no = [
            LineDecision(change_id=x.change_id, is_approved=False, reject_reason="No.")
            for x in agreement.lines
        ]
        await desk.decide(agreement, *no)
    elif had_decided == "everything":
        await desk.decide(agreement)
        await desk.decide(first)
        met = {"effective_from": dt.date(2026, 8, 15)}
        lines = decision_on(second).lines
        await desk.decide(second, *lines[:2], lines[2].model_copy(update=met))
    _copy_loan_book(desk.settings, phase_7)
    with _connect(phase_7, phase_7.db_name) as owner:
        owner.execute(JOB_OF_ALICE, {"job": desk.job_id, **WAITS})
        owner.execute(
            "INSERT INTO desk.job_events (job_id, event_no, kind, details) "
            "VALUES (%s, 1, 'waiting_for_person', '{}')",
            (desk.job_id,),
        )
    await migrate(phase_7)
    async with open_engine(phase_7, "desk_owner") as owner:
        await load_filings(owner, LOAN, read_filings(tiny_loan()))
        async with (
            open_engine(phase_7, "loanbook_app") as app,
            open_job_desk(Desk(phase_7, app, owner)) as jobs,
        ):
            job = f"/jobs/{desk.job_id}"
            if had_decided == "nothing":
                assert (await jobs.get(job))["state"] == "waiting_for_person"
                for change_set in await jobs.desk.loan_book.get_change_sets(LOAN):
                    assert change_set.expires_at is not None
                    left = change_set.expires_at - dt.datetime.now(dt.UTC)
                    assert dt.timedelta(hours=71) < left <= dt.timedelta(hours=72)
                assert (await jobs.decide(agreement)).status_code == 200
                return
            assert (await jobs.get(job))["state"] == "queued"
            assert (await jobs.kinds(job)) == ["waiting_for_person", "queued"]
            await jobs.reconciler().reconcile()
            await jobs.work()
            now = await jobs.get(job)
            if had_decided == "everything":
                assert now["state"] == "succeeded"
                return
            # Those lines go back to the agent. It only has something better for one of them.
            assert now["waiting_for"] == ["approval"]
            again = await jobs.latest("credit-agreement")
            assert [(x.term_key, x.status) for x in again.lines] == [
                ("minimum_liquidity", "pending")
            ]
            for name in ("credit-agreement", "amendment-1", "amendment-2"):
                answer = await jobs.decide(await jobs.latest(name))
                assert answer.status_code == 200, answer.text


async def test_a_filing_is_done_again_if_only_a_part_of_it_was_overtaken(desk: Desk) -> None:
    """Until now a person could approve amendment 1 before the agreement, which was then rejected.
    The agreement's date is too late for good. Its other lines aren't."""
    agreement, first, _ = await desk.run_agent()
    no = [
        LineDecision(change_id=x.change_id, is_approved=False, reject_reason="No.")
        for x in agreement.lines
    ]
    await desk.decide(agreement, *no)
    line = first.lines[0]
    assert line.term_key == agreement.lines[0].term_key
    migration = importlib.import_module("loan_desk.migrations.versions.0007_decisions")

    async def reopened() -> list[str]:
        async with desk.owner.begin() as conn:
            await conn.exec_driver_sql("UPDATE loanbook.change_sets SET redo_status = 'none'")
            await conn.exec_driver_sql(migration.REJECTED_FILINGS)
        found = await desk.rows(
            "SELECT document_id FROM loanbook.change_sets WHERE redo_status = 'open'"
        )
        return [row["document_id"] for row in found]

    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await conn.exec_driver_sql(
            "UPDATE loanbook.change_sets SET status = 'decided' "
            f"WHERE change_set_id = '{first.change_set_id}'"
        )
        await conn.exec_driver_sql(
            "UPDATE loanbook.proposed_changes SET status = 'applied' "
            f"WHERE change_id = '{line.change_id}'"
        )
        await conn.exec_driver_sql(
            "INSERT INTO loanbook.term_versions (loan_id, facility_id, term_key, value, valid, "
            "change_id, approved_by, approved_by_name, approved_at) "
            "SELECT 'tiny-loan', facility_id, term_key, new_value, '[2025-03-14,)', change_id, "
            f"'x', 'x', now() FROM loanbook.proposed_changes WHERE change_id = '{line.change_id}'"
        )
    assert await reopened() == ["credit-agreement"]
    async with desk.owner.begin() as conn:  # now nothing is left of it but that date
        await conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await conn.exec_driver_sql(
            "DELETE FROM loanbook.proposed_changes WHERE term_key <> 'maturity_date' "
            f"AND change_set_id = '{agreement.change_set_id}'"
        )
    assert await reopened() == []
