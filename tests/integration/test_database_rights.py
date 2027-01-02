"""The database keeps the roles apart, whatever the Python code does."""

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from loan_desk.db import migrate, open_engine
from loan_desk.jobs.states import create_job
from loan_desk.settings import Settings
from tests.integration.conftest import Desk
from tests.support import ALICE, LOAN

pytestmark = pytest.mark.integration

LOANBOOK_TABLES = (
    "loans",
    "facilities",
    "term_definitions",
    "change_sets",
    "proposed_facilities",
    "proposed_changes",
    "term_versions",
    "job_epochs",
)

FILINGS_TABLES = ("documents", "sections", "blocks")
DESK_TABLES = (
    "jobs",
    "job_events",
    "job_steps",
    "forms",
    "job_notes",
    "session_entries",
    "model_usage",
    "model_routes",
    "screenings",
    "procrastinate_jobs",
    "agent_oauth_values",
    "web_oauth_values",
    "web_sessions",
    "agent_sign_ins",
)


async def _error(desk: Desk, role: str, *statements: str) -> str:
    """Run the statements as a role, and return what Postgres said to the last one."""
    async with desk.owner.connect() as conn:
        await conn.execute(text(f"SET ROLE {role}"))
        for statement in statements[:-1]:
            await conn.execute(text(statement))
        with pytest.raises(DBAPIError) as refused:
            await conn.execute(text(statements[-1]))
    return str(refused.value.orig)


@pytest.mark.parametrize("role", ["desk_api", "desk_worker", "filings_app"])
async def test_no_other_role_can_touch_the_loan_book(desk: Desk, role: str) -> None:
    for table in LOANBOOK_TABLES:
        for statement in (
            f"SELECT * FROM loanbook.{table}",
            f"INSERT INTO loanbook.{table} DEFAULT VALUES",
            f"UPDATE loanbook.{table} SET loan_id = 'x'",
            f"DELETE FROM loanbook.{table}",
            f"TRUNCATE loanbook.{table}",
        ):
            assert "permission denied for schema loanbook" in await _error(desk, role, statement)


@pytest.mark.parametrize("role", ["desk_api", "desk_worker"])
async def test_the_desk_roles_cant_touch_the_audit_log(desk: Desk, role: str) -> None:
    for statement in (
        "SELECT * FROM audit.events",
        "SELECT audit.append('x','x','x','x','x','ok',NULL,NULL,'{}','x')",
    ):
        assert "permission denied for schema audit" in await _error(desk, role, statement)


async def test_the_loan_book_role_cant_hand_a_run_to_somebody_else(desk: Desk) -> None:
    for statement in (
        "UPDATE loanbook.job_epochs SET started_by = 'typed:bob'",
        "DELETE FROM loanbook.job_epochs",
    ):
        assert "permission denied" in await _error(desk, "loanbook_app", statement)


async def test_the_loan_book_role_cant_rewrite_a_term(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    for statement in (
        "UPDATE loanbook.term_versions SET value = '{}'",
        "UPDATE loanbook.term_versions SET approved_by_name = 'Somebody else'",
        "DELETE FROM loanbook.term_versions",
        "TRUNCATE loanbook.term_versions CASCADE",
        "UPDATE loanbook.term_definitions SET label = 'x'",
        "UPDATE loanbook.loans SET borrower = 'x'",
        "INSERT INTO loanbook.loans VALUES ('x', 'x', 'x')",
        "DELETE FROM loanbook.proposed_changes",
    ):
        assert "permission denied" in await _error(desk, "loanbook_app", statement)


async def test_only_a_removed_term_can_be_stored_with_a_quote_of_deleted_text(desk: Desk) -> None:
    await desk.run_agent()
    statement = "UPDATE loanbook.proposed_changes SET quotes_deleted_text = true"
    assert "can not be edited" in await _error(desk, "loanbook_app", statement)
    copy = """
        INSERT INTO loanbook.proposed_changes
          (change_id, change_set_id, facility_id, term_key, new_value, is_conditional,
           source_section, source_quote, quotes_deleted_text, agent_reason, status)
        SELECT uuidv7(), change_set_id, 'other', term_key, new_value, true, source_section,
               source_quote, true, agent_reason, 'pending'
        FROM loanbook.proposed_changes LIMIT 1
    """
    assert "only_a_removed_term_quotes" in await _error(desk, "loanbook_app", copy)


async def test_even_an_allowed_update_cant_rewrite_a_written_term_or_its_quote(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    can_only_end = "can only be given an end date, once"
    for valid in ("[2090-01-01,)", "[2024-02-01,2025-01-01)", "[2024-01-16,)", "empty"):
        statement = f"UPDATE loanbook.term_versions SET valid = '{valid}'"
        assert can_only_end in await _error(desk, "loanbook_app", statement)
    close = "UPDATE loanbook.term_versions SET valid = '[2024-01-16,2025-01-01)'"
    assert can_only_end in await _error(desk, "loanbook_app", close, close)

    for change in ("source_quote = 'Forged words'", "status = 'rejected'"):
        for where in ("status = 'applied'", "true"):
            statement = f"UPDATE loanbook.proposed_changes SET {change} WHERE {where}"
            assert "can not be edited" in await _error(desk, "loanbook_app", statement)


async def test_a_submitted_proposal_is_frozen_in_the_database_too(desk: Desk) -> None:
    await desk.run_agent()
    for change in (
        "source_quote = 'Forged words'",
        "new_value = '{}'",
        "effective_from = effective_from + 1",
    ):
        statement = f"UPDATE loanbook.proposed_changes SET {change}"
        assert "can not be edited" in await _error(desk, "loanbook_app", statement)


@pytest.mark.parametrize("role", ["filings_app", "loanbook_app"])
async def test_the_roles_that_read_filings_cant_change_them(desk: Desk, role: str) -> None:
    async with desk.owner.connect() as conn:
        await conn.execute(text(f"SET ROLE {role}"))
        for table in FILINGS_TABLES:
            assert await conn.scalar(text(f"SELECT count(*) FROM filings.{table}"))
    for table in FILINGS_TABLES:
        for statement in (
            f"INSERT INTO filings.{table} DEFAULT VALUES",
            f"UPDATE filings.{table} SET document_id = 'x'",
            f"DELETE FROM filings.{table}",
            f"TRUNCATE filings.{table} CASCADE",
        ):
            assert "permission denied" in await _error(desk, role, statement)


@pytest.mark.parametrize("role", ["desk_api", "desk_worker"])
async def test_the_desk_roles_cant_read_filings(desk: Desk, role: str) -> None:
    for table in FILINGS_TABLES:
        statement = f"SELECT * FROM filings.{table}"
        assert "permission denied for schema filings" in await _error(desk, role, statement)


@pytest.fixture
async def with_job(desk: Desk) -> Desk:
    async with desk.owner.begin() as conn:
        await create_job(conn, ALICE, LOAN, "a key")
    return desk


async def test_what_the_job_roles_cant_do(with_job: Desk) -> None:
    """The API starts jobs and the worker runs them. Neither can rewrite what happened."""
    usage = (
        "INSERT INTO desk.model_usage (job_id, document_id, attempt, model_source, model, "
        "started_at, seconds, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, "
        "usd) SELECT job_id, 'x', 1, 'claude', 'x', now(), 0, 0, 0, 0, 0, 0 FROM desk.jobs"
    )
    for role in ("desk_api", "desk_worker"):
        for statement in (
            "UPDATE desk.jobs SET started_by = 'typed:bob'",
            "UPDATE desk.jobs SET loan_id = 'x'",
            "DELETE FROM desk.jobs",
            "UPDATE desk.job_events SET kind = 'x'",
            "DELETE FROM desk.job_events",
            "UPDATE desk.model_usage SET usd = 0",
            "DELETE FROM desk.model_usage",
            "UPDATE desk.model_usage SET route_id = NULL",
            "UPDATE desk.model_routes SET model = 'x'",
            "UPDATE desk.model_routes SET passed_on = NULL",
            "DELETE FROM desk.model_routes",
            "UPDATE desk.screenings SET section_ids = '{}'",
            "DELETE FROM desk.screenings",
            "DELETE FROM desk.procrastinate_jobs",
            "UPDATE desk.session_entries SET entry = '{}'",
            "DELETE FROM desk.session_entries",
            "UPDATE desk.decisions SET decision = '{}'",
            "UPDATE desk.decisions SET subject = 'id-of-bob'",
            "DELETE FROM desk.decisions",
            "UPDATE desk.forms SET details = '{}'",
            "UPDATE desk.forms SET loan_id = 'x'",
            "DELETE FROM desk.forms",
            "UPDATE desk.job_notes SET job_id = job_id",
            "UPDATE desk.job_notes SET note_key = 'x'",
            "DELETE FROM desk.job_notes",
        ):
            assert "permission denied" in await _error(with_job, role, statement), statement
    assert "permission denied" in await _error(with_job, "desk_api", usage)
    for statement in (
        "SELECT * FROM desk.session_entries",
        "UPDATE desk.jobs SET claim_id = NULL",
        "UPDATE desk.job_steps SET state = 'done'",
        "DELETE FROM desk.job_steps",
        "INSERT INTO desk.forms DEFAULT VALUES",
        "SELECT * FROM desk.job_notes",
        "INSERT INTO desk.job_notes DEFAULT VALUES",
        "INSERT INTO desk.model_routes DEFAULT VALUES",
        "INSERT INTO desk.screenings DEFAULT VALUES",
        "UPDATE desk.screenings SET outcome = 'reported'",
        "UPDATE desk.job_notes SET note = 'x'",
    ):
        assert "permission denied" in await _error(with_job, "desk_api", statement), statement
    for statement in (
        "INSERT INTO desk.jobs DEFAULT VALUES",
        "SELECT * FROM desk.procrastinate_periodic_defers",
        "SELECT decision FROM desk.decisions",
        "INSERT INTO desk.decisions DEFAULT VALUES",
        "UPDATE desk.forms SET answer = '{}'",
        "UPDATE desk.forms SET answered_by = 'id-of-alice'",
    ):
        assert "permission denied" in await _error(with_job, "desk_worker", statement)
    for role in ("filings_app", "loanbook_app"):
        for table in DESK_TABLES:
            statement = f"SELECT * FROM desk.{table}"
            assert "permission denied for schema desk" in await _error(with_job, role, statement)


async def test_the_worker_can_renew_the_agents_sign_ins_and_nothing_else(desk: Desk) -> None:
    """An approver's tokens are out of its reach, whatever is in its settings."""
    async with desk.owner.connect() as conn:
        await conn.execute(text("SET ROLE desk_worker"))
        await conn.execute(text("SELECT * FROM desk.agent_oauth_values FOR UPDATE"))
        await conn.execute(text("SELECT * FROM desk.agent_sign_ins"))
        await conn.execute(
            text("UPDATE desk.agent_oauth_values SET value = '', expires_at = now()")
        )
    for statement in (
        *(
            f"{verb} desk.{table}{rest}"
            for table in ("web_oauth_values", "web_sessions")
            for verb, rest in (
                ("SELECT * FROM", ""),
                ("INSERT INTO", " DEFAULT VALUES"),
                ("UPDATE", " SET expires_at = now()"),
                ("DELETE FROM", ""),
                ("TRUNCATE", ""),
            )
        ),
        "INSERT INTO desk.agent_oauth_values (store_key, value) VALUES ('x', '')",
        "UPDATE desk.agent_oauth_values SET store_key = 'x'",
        "DELETE FROM desk.agent_oauth_values",
        "UPDATE desk.agent_sign_ins SET signed_in_at = now()",
        "DELETE FROM desk.agent_sign_ins",
    ):
        assert "permission denied" in await _error(desk, "desk_worker", statement), statement


async def test_the_database_keeps_one_active_job_for_a_loan(with_job: Desk) -> None:
    second = """
        INSERT INTO desk.jobs (job_id, loan_id, started_by, started_by_name, idempotency_key, state)
        VALUES (uuidv7(), 'tiny-loan', 'typed:bob', 'Bob', 'another key', 'queued')
    """
    assert "one_active_job_per_loan" in await _error(with_job, "desk_api", second)


async def test_the_audit_function_ignores_the_callers_search_path(desk: Desk) -> None:
    (function,) = await desk.rows(
        "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = 'audit.append'::regproc"
    )
    assert function["prosecdef"]
    assert function["proconfig"] == ["search_path=pg_catalog"]


async def test_app_roles_append_to_the_audit_log_only_through_its_function(desk: Desk) -> None:
    append = "SELECT audit.append('s','n','c','filings','t','ok',NULL,NULL,'{}','x')"
    async with desk.owner.begin() as conn:
        await conn.execute(text("SET LOCAL ROLE filings_app"))
        await conn.execute(text(append))
    for role in ("filings_app", "loanbook_app"):
        for statement in (
            "INSERT INTO audit.events (server, tool, outcome, subject_ids, arguments_sha256) "
            "VALUES ('x', 'x', 'ok', '{}', 'x')",
            "UPDATE audit.events SET outcome = 'ok'",
            "DELETE FROM audit.events",
            "TRUNCATE audit.events",
        ):
            assert "permission denied" in await _error(desk, role, statement)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit.events SET actor_name = 'Nobody'",
        "UPDATE audit.events SET actor_name = 'Nobody' WHERE false",
        "DELETE FROM audit.events",
        "TRUNCATE audit.events",
    ],
)
async def test_even_the_owner_cant_change_an_audit_row_by_accident(
    desk: Desk, statement: str
) -> None:
    assert await desk.count("audit.events") == 2  # the seed and its filings
    replica = "SET session_replication_role = replica"  # switches ordinary triggers off
    for statements in ((statement,), (replica, statement)):
        assert "append-only" in await _error(desk, "desk_owner", *statements)
    assert await desk.count("audit.events") == 2


async def test_migrating_again_changes_nothing_but_the_password(settings: Settings) -> None:
    await migrate(settings)
    changed = settings.model_copy(update={"loanbook_db_password": SecretStr("new-FAKEFAKEFAKE")})
    await migrate(changed)
    try:
        async with open_engine(changed, "loanbook_app") as engine, engine.connect() as conn:
            assert await conn.scalar(text("SELECT current_user")) == "loanbook_app"
        with pytest.raises(OperationalError, match="password authentication failed"):
            async with open_engine(settings, "loanbook_app") as engine, engine.connect():
                pass
    finally:
        await migrate(settings)  # the role belongs to the whole server, so put it back


def test_a_role_without_a_password_cant_sign_in(settings: Settings) -> None:
    for role in ("filings_app", "desk_api", "desk_worker"):
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                host=settings.db_host,
                port=settings.db_port,
                dbname=settings.db_name,
                user=role,
                password="FAKEFAKEFAKE",
            )
