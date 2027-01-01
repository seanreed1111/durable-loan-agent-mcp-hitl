"""Where each loan term comes from, as the loan book and the audit log tell it together."""

import datetime as dt

import pytest

from loan_desk.audit.show import AuditProblem, show_calls, show_trace
from loan_desk.audit.trace import TermTrace, calls_of_job, trace_term
from loan_desk.loanbook.models import LineDecision
from tests.integration.conftest import Desk, decision_on
from tests.support import ALICE, DANA, LOAN

pytestmark = pytest.mark.integration


def shown(trace: TermTrace) -> str:
    lines: list[str] = []
    try:
        show_trace(trace, lines.append)
    except AuditProblem as problem:
        lines.append(f"FAILED: {problem}")
    return "\n".join(lines)


@pytest.fixture
async def approved(desk: Desk) -> Desk:
    """All three filings, with a line that was rejected once and proposed again."""
    agreement, *_ = await desk.run_agent()
    no = agreement.lines[2]
    answers = [
        LineDecision(change_id=x.change_id, is_approved=x != no, reject_reason="No." * (x == no))
        for x in agreement.lines
    ]
    await desk.decide(agreement, *answers)
    again = await desk.run_agent()
    met = {"effective_from": dt.date(2026, 8, 15)}
    for change_set in again:
        if change_set.status == "pending":
            lines = decision_on(change_set).lines
            waits = [x.change_id for x in change_set.lines if x.is_conditional]
            await desk.decide(
                change_set,
                *(x.model_copy(update=met) if x.change_id in waits else x for x in lines),
            )
    return desk


async def traces(desk: Desk, where: str = "true") -> list[TermTrace]:
    versions = await desk.rows(
        f"SELECT term_version_id FROM loanbook.term_versions WHERE {where} ORDER BY 1"
    )
    return [await trace_term(desk.app, version["term_version_id"]) for version in versions]


async def change(desk: Desk, *statements: str) -> None:
    """As somebody with all rights on the database, who switches off the triggers and the keys."""
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await conn.exec_driver_sql("ALTER TABLE audit.events DISABLE TRIGGER USER")
        for statement in statements:
            assert (await conn.exec_driver_sql(statement)).rowcount != 0, statement
        await conn.exec_driver_sql(
            "ALTER TABLE audit.events ENABLE ALWAYS TRIGGER events_are_append_only"
        )


async def test_every_term_leads_to_an_approver_and_a_row_of_the_approval(approved: Desk) -> None:
    found = await traces(approved)
    assert len(found) == 8
    for trace in found:
        assert trace.approval is not None
        assert trace.approval.actor_sub == trace.approved_by == DANA.subject
        assert trace.submission is not None
        assert trace.submission.actor_sub == trace.proposal.proposed_by == ALICE.subject
        assert trace.submission.event_id < trace.approval.event_id
        assert trace.proposal.job_id == approved.job_id
        line = trace.line
        section = await approved.filings.read_section(
            LOAN, trace.proposal.document_id, line.source_section
        )
        assert section is not None
        assert line.source_quote in section.text.replace("\n", " ")
        assert trace.problems == ()
        assert not trace.is_from_before_hashes
        assert "FAILED" not in shown(trace)


WITHOUT_THE_LOAN_BOOK = """
SET LOCAL session_replication_role = replica;
INSERT INTO loanbook.proposed_changes
SELECT (jsonb_populate_record(c, jsonb_build_object(
          'change_id', gen_random_uuid(), 'term_key', 'made_up'))).*
FROM loanbook.proposed_changes c WHERE status = 'applied' LIMIT 1;
INSERT INTO loanbook.term_definitions
SELECT 'made_up', label, value_kind, is_per_facility FROM loanbook.term_definitions LIMIT 1;
INSERT INTO loanbook.term_versions (loan_id, facility_id, term_key, value, valid, change_id,
                                    approved_by, approved_by_name, approved_at)
SELECT v.loan_id, c.facility_id, 'made_up', c.new_value, v.valid, c.change_id, v.approved_by,
       v.approved_by_name, v.approved_at
FROM loanbook.proposed_changes c, loanbook.term_versions v WHERE c.term_key = 'made_up' LIMIT 1
"""


async def test_a_term_that_nobody_approved_is_found_out(approved: Desk) -> None:
    """Somebody with all rights on the database writes one, in the name of an approver."""
    async with approved.owner.begin() as conn:
        for statement in WITHOUT_THE_LOAN_BOOK.split(";"):
            await conn.exec_driver_sql(statement)
    (made_up,) = await approved.rows(
        "SELECT term_version_id FROM loanbook.term_versions WHERE term_key = 'made_up'"
    )
    trace = await trace_term(approved.app, made_up["term_version_id"])
    assert trace.approval is None
    told = shown(trace)
    assert "The audit log has no row in which Dana approved this value." in told
    assert "FAILED" in told


_MATURITY = "WHERE term_key = 'maturity_date'"
_OTHER_VALUE = """value = jsonb_set(value, '{date}', '"2099-01-01"')"""


@pytest.mark.parametrize(
    ("statements", "said"),
    [
        (
            [f"UPDATE loanbook.term_versions SET approved_by = 'id-of-bob' {_MATURITY}"],
            "no row in which Dana approved this value",
        ),
        (
            [f"UPDATE loanbook.term_versions SET approved_by_name = 'Bob' {_MATURITY}"],
            "The approver's name or the time isn't the one in the audit log.",
        ),
        (
            [f"UPDATE loanbook.term_versions SET approved_at = '2020-01-01' {_MATURITY}"],
            "The approver's name or the time isn't the one in the audit log.",
        ),
        (
            [f"UPDATE loanbook.term_versions SET {_OTHER_VALUE} {_MATURITY}"],
            "The value isn't the one that was proposed and approved.",
        ),
        (  # in both places, so that they fit each other
            [
                f"UPDATE loanbook.term_versions SET {_OTHER_VALUE} {_MATURITY}",
                "UPDATE loanbook.proposed_changes c SET new_value = v.value "
                "FROM loanbook.term_versions v WHERE v.change_id = c.change_id",
            ],
            "The proposal isn't what it was when it was sent in and approved.",
        ),
        (
            [
                "UPDATE loanbook.term_versions SET valid = daterange('2020-01-01', upper(valid)) "
                f"{_MATURITY} AND lower(valid) = '2024-01-16'"
            ],
            "The first day isn't the one that was approved.",
        ),
        (  # again in both places
            [
                "UPDATE loanbook.term_versions SET valid = daterange('2020-01-01', upper(valid)) "
                f"{_MATURITY} AND lower(valid) = '2024-01-16'",
                "UPDATE loanbook.proposed_changes SET effective_from = '2020-01-01' "
                f"{_MATURITY} AND effective_from = '2024-01-16'",
            ],
            "The first day isn't the one that was approved.",
        ),
        (
            [
                "UPDATE loanbook.term_versions SET valid = daterange(lower(valid), '2024-02-01') "
                f"{_MATURITY} AND lower(valid) = '2024-01-16'"
            ],
            "The last day doesn't fit the next value of this term.",
        ),
        (
            [
                f"UPDATE loanbook.term_versions SET facility_id = 'all' {_MATURITY} "
                "AND lower(valid) = '2024-01-16'"
            ],
            "The proposal was for another loan, facility or term.",
        ),
        (
            ["UPDATE loanbook.facilities SET name = 'Another Loan' WHERE facility_id <> 'all'"],
            "The proposal isn't what it was when it was sent in and approved.",
        ),
        (
            [f"UPDATE loanbook.proposed_changes SET source_quote = 'Other words.' {_MATURITY}"],
            "The proposal isn't what it was when it was sent in and approved.",
        ),
        (
            ["UPDATE loanbook.change_sets SET proposed_by_name = 'Bob'"],
            "The proposal isn't what it was when it was sent in and approved.",
        ),
        (
            ["UPDATE loanbook.change_sets SET proposed_by = 'id-of-bob'"],
            "no row in which Alice's job sent this proposal in",
        ),
        (
            ["UPDATE audit.events SET outcome = 'refused' WHERE tool = 'submit_change_set'"],
            "no row in which Alice's job sent this proposal in",
        ),
        (
            ["UPDATE audit.events SET outcome = 'refused' WHERE tool = 'decide_change_set'"],
            "no row in which Dana approved this value",
        ),
    ],
)
async def test_whatever_was_changed_since_is_found_out(
    approved: Desk, statements: list[str], said: str
) -> None:
    await change(approved, *statements)
    found = "\n".join([shown(trace) for trace in await traces(approved)])
    assert said in found
    assert "FAILED: this value or its proposal was written or changed without" in found


async def test_a_term_from_before_phase_11_can_be_traced_as_far_as_the_log_goes(
    approved: Desk,
) -> None:
    """Its rows have no hash of the proposal, and the names may be from before people signed in."""
    await change(
        approved,
        "UPDATE audit.events SET subject_ids = (subject_ids - 'payload_sha256' - 'decided_at')",
        """
        UPDATE audit.events e SET actor_sub = 'typed:dana', subject_ids = jsonb_set(
          subject_ids, '{lines}', (SELECT jsonb_agg(line - 'starts')
                                   FROM jsonb_array_elements(subject_ids -> 'lines') line))
        WHERE tool = 'decide_change_set'
        """,
        "UPDATE audit.events SET actor_sub = 'typed:alice' WHERE tool = 'submit_change_set'",
        "UPDATE loanbook.term_versions SET approved_by = 'typed:dana'",
        "UPDATE loanbook.change_sets SET proposed_by = 'typed:alice'",
    )
    for trace in await traces(approved):
        assert trace.problems == ()
        told = shown(trace)
        assert "Alice (a typed name, from before sign-in), whose job" in told
        assert "Dana (a typed name, from before sign-in), 20" in told
        assert "before phase 11" in told
        assert "FAILED" not in told


async def test_a_row_that_nobody_can_read_is_reported_and_isnt_a_crash(approved: Desk) -> None:
    for odd in ("at = 'infinity'", "subject_ids = '[]'", "subject_ids = '{\"a\": 1e5000}'"):
        await change(approved, f"UPDATE audit.events SET {odd} WHERE tool = 'submit_change_set'")
        with pytest.raises(AuditProblem, match="can't be read"):
            await calls_of_job(approved.app, approved.job_id)


async def test_the_calls_of_a_job_are_shown_without_anything_that_could_fool_a_reader(
    approved: Desk,
) -> None:
    calls = await calls_of_job(approved.app, approved.job_id)
    assert [c.event_id for c in calls] == sorted(c.event_id for c in calls)
    assert {c.tool for c in calls} >= {"propose_changes", "submit_change_set", "decide_change_set"}
    planted = calls[0].model_copy(
        update={"tool": "x\x1b[2J", "subject_ids": {"document_id": "a\u202eb\nApproved"}}
    )
    lines: list[str] = []
    show_calls(approved.job_id, [planted], lines.append)
    said = "\n".join(lines)
    assert "\x1b" not in said
    assert "\u202e" not in said
    assert "document_id ab Approved" in said
