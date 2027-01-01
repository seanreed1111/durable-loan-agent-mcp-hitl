"""`desk audit verify`: whatever somebody with all rights on the database does to the log shows."""

import json
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from sqlalchemy import text

from loan_desk.audit.show import AuditProblem, show_check
from loan_desk.audit.trace import reading
from loan_desk.audit.verify import (
    BEFORE_THE_FIRST,
    Checked,
    canonical_json,
    check_log,
    read_row,
)
from loan_desk.db import migrate, open_engine
from loan_desk.settings import Settings
from tests.integration.conftest import Desk, _connect
from tests.integration.test_upgrade import _old_database

pytestmark = pytest.mark.integration


@pytest.fixture
async def used(desk: Desk) -> Desk:
    """A log with the rows of a whole job in it, and of its approvals."""
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    assert (await check_log(desk.app)).is_intact
    return desk


async def tamper(desk: Desk, *statements: str) -> None:
    """As the owner, with the triggers switched off."""
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE audit.events DISABLE TRIGGER USER")
        for statement in statements:
            assert (await conn.exec_driver_sql(statement)).rowcount != 0, statement
        await conn.exec_driver_sql(
            "ALTER TABLE audit.events ENABLE ALWAYS TRIGGER events_are_append_only"
        )


def said(checked: Checked, expected: str | None = None) -> str:
    """What the command says, and whether it fails."""
    lines: list[str] = []
    try:
        show_check(checked, expected, lines.append)
    except AuditProblem as problem:
        lines.append(f"FAILED: {problem}")
    return "\n".join(lines)


async def test_an_untouched_log_is_intact(used: Desk) -> None:
    rows = await used.rows("SELECT * FROM audit.events ORDER BY event_id")
    assert rows[0]["prev_sha256"] == BEFORE_THE_FIRST
    checked = await check_log(used.app)
    assert (checked.rows, checked.last_sha256) == (len(rows), rows[-1]["row_sha256"])
    assert f"The audit log is intact: {len(rows)} rows" in said(checked)
    assert f"Last hash: {rows[-1]['row_sha256']}" in said(checked)
    assert "before phase 11" not in said(checked)


@pytest.mark.parametrize(
    "change",
    [
        "actor_sub = 'id-of-bob'",
        "actor_name = 'Bob'",
        "client_id = 'desk-web'",
        "server = 'filings'",
        "tool = 'get_terms'",
        "outcome = 'refused'",
        "job_id = NULL",
        "job_id = gen_random_uuid()",
        "tool_use_id = 'toolu_9'",
        'subject_ids = subject_ids || \'{"loan_id": "other"}\'',
        "subject_ids = '[]'",
        "arguments_sha256 = repeat('a', 64)",
        "at = at + interval '1 microsecond'",
        "at = 'infinity'",
        "at = (to_char(at, 'YYYY-MM-DD HH24:MI:SS.USTZH') || ' BC')::timestamptz",
        "subject_ids = (repeat('[', 5000) || repeat(']', 5000))::jsonb",
        "row_sha256 = repeat('a', 64)",
        "prev_sha256 = repeat('a', 64)",
    ],
)
async def test_every_column_of_a_row_counts(used: Desk, change: str) -> None:
    await tamper(
        used, f"UPDATE audit.events SET {change} WHERE event_id = 4 AND tool = 'submit_change_set'"
    )
    checked = await check_log(used.app)
    assert not checked.is_intact
    assert "Row 4 " in said(checked) or "on row 4," in said(checked)
    assert "FAILED: the audit log was changed" in said(checked)


HASHES = """
CREATE PROCEDURE pg_temp.write_again(since bigint) LANGUAGE plpgsql AS $$
DECLARE
  event audit.events;
  last text := coalesce((SELECT row_sha256 FROM audit.events WHERE event_id < since
                         ORDER BY event_id DESC LIMIT 1), repeat('0', 64));
BEGIN
  UPDATE audit.events SET prev_sha256 = 'x' || event_id WHERE event_id >= since;
  FOR event IN SELECT * FROM audit.events WHERE event_id >= since ORDER BY event_id LOOP
    event.prev_sha256 := last;
    last := audit.hash_of(event);
    UPDATE audit.events SET prev_sha256 = event.prev_sha256, row_sha256 = last
    WHERE event_id = event.event_id;
  END LOOP;
END;
$$;
"""


async def test_a_row_that_is_taken_out_shows(used: Desk) -> None:
    everything = await used.count("audit.events")
    await tamper(used, "DELETE FROM audit.events WHERE event_id = 5")
    checked = await check_log(used.app)
    assert checked.rows == everything - 1
    assert checked.problem_count == 1
    assert "Row 6 doesn't follow on row 4" in said(checked)


async def test_a_row_that_nobody_can_read_doesnt_hide_the_others(used: Desk) -> None:
    await tamper(
        used,
        "UPDATE audit.events SET subject_ids = (repeat('[', 5000) || repeat(']', 5000))::jsonb "
        "WHERE event_id = 4",
        "UPDATE audit.events SET tool = 'x' WHERE event_id = 6",
    )
    shown = said(await check_log(used.app))
    assert "Row 4 can't be read" in shown
    assert "Row 6 was changed" in shown


async def test_two_rows_that_change_places_show(used: Desk) -> None:
    await tamper(
        used,
        "ALTER TABLE audit.events ALTER COLUMN event_id SET GENERATED BY DEFAULT",
        "UPDATE audit.events SET event_id = 999 WHERE event_id = 4",
        "UPDATE audit.events SET event_id = 4 WHERE event_id = 5",
        "UPDATE audit.events SET event_id = 5 WHERE event_id = 999",
    )
    shown = said(await check_log(used.app))
    assert "Row 4 doesn't follow on row 3" in shown
    assert "Row 5 was changed" in shown


async def test_a_row_that_is_put_in_shows_even_with_a_good_hash_of_its_own(used: Desk) -> None:
    """Somebody makes up an approval that fits the row before it."""
    await tamper(
        used,
        "DELETE FROM audit.events WHERE event_id = 5",
        """
        DO $$
        DECLARE made_up audit.events;
        BEGIN
          SELECT * INTO made_up FROM audit.events WHERE event_id = 4;
          made_up.event_id := 5;
          made_up.tool := 'decide_change_set';
          made_up.prev_sha256 := made_up.row_sha256;
          made_up.row_sha256 := audit.hash_of(made_up);
          INSERT INTO audit.events OVERRIDING SYSTEM VALUE SELECT made_up.*;
        END;
        $$
        """,
    )
    checked = await check_log(used.app)
    assert checked.problem_count == 1
    assert "Row 6 doesn't follow on row 5" in said(checked)


async def test_the_first_row_is_checked_too(used: Desk) -> None:
    await tamper(used, "DELETE FROM audit.events WHERE event_id = 1")
    assert "Row 2 doesn't follow on nothing" in said(await check_log(used.app))


async def test_a_log_whose_end_is_cut_off_only_shows_with_a_hash_from_before(used: Desk) -> None:
    before = await check_log(used.app)
    await tamper(used, "DELETE FROM audit.events WHERE event_id > 5")
    now = await check_log(used.app)
    assert now.is_intact
    assert "This can't see if the end was cut off" in said(now)
    now = await check_log(used.app, before.last_sha256)
    assert now.rows_since_expected is None
    assert "the end was cut off, or all of it was written again" in said(now, before.last_sha256)


async def test_a_log_that_is_emptied_shows_with_a_hash_from_before(used: Desk) -> None:
    before = await check_log(used.app)
    await tamper(used, "DELETE FROM audit.events")
    now = await check_log(used.app, before.last_sha256)
    assert (now.rows, now.last_sha256) == (0, BEFORE_THE_FIRST)
    assert "FAILED" in said(now, before.last_sha256)


async def test_a_log_that_is_written_again_only_shows_with_a_hash_from_before(used: Desk) -> None:
    """What the chain can't do alone: an owner knows how to make good hashes."""
    before = await check_log(used.app)
    await tamper(
        used,
        HASHES,
        "UPDATE audit.events SET actor_name = 'Nobody' WHERE event_id = 4",
        "CALL pg_temp.write_again(4)",
    )
    assert (await check_log(used.app)).is_intact
    assert "FAILED" in said(await check_log(used.app, before.last_sha256), before.last_sha256)


async def test_a_hash_from_before_is_still_good_once_the_log_has_gone_on(used: Desk) -> None:
    before = await check_log(used.app)
    now = await check_log(used.app, before.last_sha256)
    assert "The hash you gave is still the last one." in said(now, before.last_sha256)
    assert "can't see" not in said(now, before.last_sha256)
    await used.settle("amendment-1")
    now = await check_log(used.app, before.last_sha256)
    assert "The hash you gave is still there, with 1 row since." in said(now, before.last_sha256)


# --- Both sides work the hash out alike -------------------------------------------------

_TEXT = st.text(st.characters(exclude_characters="\x00", exclude_categories=["Cs"]), max_size=20)
_NUMBER = st.integers(-(10**30), 10**30) | st.floats(allow_nan=False, allow_infinity=False)
_JSON = st.recursive(
    st.none() | st.booleans() | _TEXT | _NUMBER,
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(_TEXT, inner, max_size=4),
    max_leaves=12,
)


def test_python_and_postgres_write_the_same_json(settings: Settings) -> None:
    with _connect(settings, settings.db_name) as conn:

        @hypothesis_settings(max_examples=300, deadline=None)
        @given(data=_JSON)
        def same(data: Any) -> None:
            found = conn.execute(
                "SELECT audit.canonical_json(d), d::text FROM (SELECT %s::jsonb AS d) x",
                (json.dumps(data),),
            ).fetchone()
            assert found is not None
            ours, raw = found
            assert canonical_json(read_row(raw)) == ours

        same()


# --- Rows from before phase 11 ----------------------------------------------------------


async def test_old_rows_join_the_chain_and_the_log_says_so(template: Settings) -> None:
    with _old_database(template, "0009") as settings:
        with _connect(settings, settings.db_name) as owner:
            for name in ("Älice", "Bob \U0001f600", None):
                owner.execute(
                    "SELECT audit.append('s', %s, 'desk-web', 'loanbook', 'get_terms', 'ok', %s, "
                    'NULL, \'{"b": [1, {"é": null}], "a": "x\\ny"}\', repeat(\'0\', 64))',
                    (name, uuid4()),
                )
            old = owner.execute(
                "SELECT to_jsonb(e) FROM audit.events e ORDER BY event_id"
            ).fetchall()
        await migrate(settings)
        async with open_engine(settings, "loanbook_app") as app:
            checked = await check_log(app)
            assert (checked.rows, checked.is_intact) == (4, True)
            assert checked.rows_before_chain == 3
            assert "The first 3 are from before phase 11" in said(checked)
        with _connect(settings, settings.db_name) as owner:
            now = owner.execute(
                "SELECT to_jsonb(e) - 'prev_sha256' - 'row_sha256' FROM audit.events e "
                "ORDER BY event_id"
            ).fetchall()
            assert now[:3] == old  # nothing else about them has changed
            assert now[3][0]["subject_ids"] == {"rows_before": 3}
            with pytest.raises(Exception, match="append-only"):
                owner.execute("SET session_replication_role = replica")
                owner.execute("DELETE FROM audit.events")


async def test_a_new_database_starts_with_an_empty_log(settings: Settings) -> None:
    async with open_engine(settings, "loanbook_app") as app:
        checked = await check_log(app)
    assert (checked.rows, checked.last_sha256) == (0, BEFORE_THE_FIRST)
    assert "intact: 0 rows" in said(checked)


async def test_the_check_reads_and_changes_nothing(used: Desk) -> None:
    async with reading(used.app) as conn:
        assert await conn.scalar(text("SHOW transaction_read_only")) == "on"
        assert await conn.scalar(text("SHOW transaction_timeout")) == "0"
        with pytest.raises(Exception, match="read-only transaction"):
            await conn.execute(
                text("SELECT audit.append('s','n','c','loanbook','t','ok',NULL,NULL,'{}','x')")
            )
