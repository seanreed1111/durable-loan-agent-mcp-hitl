"""What a person's decision does to the job that waits for it, and what happens when one of the
programs in between isn't there or dies.

The API runs in the test's own process. ``test_approving_in_the_browser.py`` goes through the pages,
and ``test_kill_the_api.py`` kills a real one.
"""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator, Sequence
from uuid import UUID

import pytest

from loan_desk.agent.runner import AgentStopped
from loan_desk.jobs.decisions import Deliverer, StoredDecision, on_their_way
from loan_desk.loanbook.models import ChangeSet, Decision, DecisionResult, Refused
from loan_desk.mcp_client import ServerUnreachable, ToolCallFailed
from loan_desk.ports import ApprovalBook, RoleMissing, SignInNeeded
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import LOAN

pytestmark = pytest.mark.integration

AGREEMENT, FIRST, SECOND = "credit-agreement", "amendment-1", "amendment-2"
LIQUIDITY = 2
NOW = dt.timedelta(0)


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as job_desk:
        yield job_desk


async def proposed(jobs: JobDesk) -> str:
    """A job that waits for an approver."""
    job = await jobs.started()
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    return job


async def decided(
    jobs: JobDesk, document_id: str, *rejected: int, **options: str
) -> DecisionResult:
    answer = await jobs.decide(await jobs.latest(document_id), *rejected, **options)
    assert answer.status_code == 200, answer.text
    return DecisionResult.model_validate(answer.json())


async def count_written(jobs: JobDesk) -> int:
    return await jobs.desk.count("loanbook.term_versions")


# --- The job goes on --------------------------------------------------------------------


async def test_bob_approves_two_and_rejects_one_and_the_same_job_proposes_a_better_line(
    jobs: JobDesk,
) -> None:
    job = await proposed(jobs)
    wrong = (await jobs.latest(AGREEMENT)).lines[LIQUIDITY]
    assert str(wrong.new_value).startswith("USD 50,000,000")
    result = await decided(jobs, AGREEMENT, LIQUIDITY, reason="A zero too many.")
    assert [line.status for line in result.lines] == ["applied", "applied", "rejected"]
    assert (await jobs.get(job))["state"] == "queued"  # nobody has to resume it
    await jobs.work()

    now = await jobs.get(job)
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval"])
    better = await jobs.latest(AGREEMENT)
    assert str(better.job_id) == job.removeprefix("/jobs/")
    assert [(str(x.new_value).split(",")[0], x.status) for x in better.lines] == [
        ("USD 5", "pending")
    ]
    for name in (AGREEMENT, FIRST, SECOND):
        await decided(jobs, name)
    await jobs.work()
    done = await jobs.get(job)
    assert (done["state"], done["not_written"]) == ("succeeded", [])
    assert await count_written(jobs) == 8
    kinds = await jobs.kinds(job)
    assert kinds.count("filing_decided") == 4
    assert kinds.count("filing_reopened") == 2  # amendment 2 changes that amount too


async def test_the_job_only_goes_on_when_there_is_something_to_do(jobs: JobDesk) -> None:
    job = await proposed(jobs)
    await decided(jobs, AGREEMENT)
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert await jobs.queued() == []
    await decided(jobs, FIRST)
    await decided(jobs, SECOND)
    assert (await jobs.get(job))["state"] == "queued"
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"


async def test_a_filing_shows_that_it_is_done_again(jobs: JobDesk) -> None:
    job = await proposed(jobs)
    await decided(jobs, AGREEMENT, LIQUIDITY)
    real = jobs.agent

    class Looks:
        seen: list[str] = []  # noqa: RUF012

        async def work_on(self, task, *rest: object, **options: object) -> str:
            self.seen += [f["state"] for f in (await jobs.get(job))["filings"]]
            return await real.work_on(task, *rest, **options)  # ty: ignore

    jobs.agent = looks = Looks()
    await jobs.work()
    assert looks.seen[:3] == ["again", "submitted", "submitted"]


async def test_what_was_rejected_for_good_is_in_the_report(jobs: JobDesk) -> None:
    job = await proposed(jobs)
    await decided(jobs, AGREEMENT)
    await decided(jobs, FIRST)
    await decided(jobs, SECOND, 2, reason="conditions_not_met")
    await jobs.work()
    done = await jobs.get(job)
    assert done["state"] == "succeeded"
    assert done["not_written"] == [
        {
            "document_id": SECOND,
            "term": "Minimum liquidity, Whole loan",
            "value": "USD 3,000,000, on the last day of each fiscal quarter",
            "why": "its conditions won't be met",
        }
    ]


async def test_a_decision_while_the_job_is_running_isnt_lost(jobs: JobDesk) -> None:
    """Bob decides on the first filing while the agent is at the second."""
    job = await jobs.started()
    real, has_decided = jobs.agent, False

    class Interrupted:
        async def work_on(self, task, *rest: object, **options: object) -> str:
            nonlocal has_decided
            if task.filing.document_id == FIRST and not has_decided:
                has_decided = True
                await decided(jobs, AGREEMENT, LIQUIDITY)
            return await real.work_on(task, *rest, **options)  # ty: ignore

    jobs.agent = Interrupted()
    await jobs.work()
    assert (await jobs.latest(AGREEMENT)).revision == 2
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


async def test_a_decision_in_the_moment_the_worker_leaves_isnt_lost(jobs: JobDesk) -> None:
    """The worker has looked for the last time and seen nothing to do. Then Bob rejects a line, and
    only after that does the worker say that the job waits for a person."""
    job = await jobs.started()
    real = jobs.desk.loan_book
    has_decided = False

    class LateNews:
        def __getattr__(self, name: str):
            return getattr(real, name)

        async def get_change_sets(self, loan_id: str, **options) -> Sequence[ChangeSet]:
            nonlocal has_decided
            seen = await real.get_change_sets(loan_id, **options)
            steps = (await jobs.get(job))["filings"]
            is_done = len(seen) == 3 and all(step["state"] == "submitted" for step in steps)
            if is_done and not has_decided:
                has_decided = True
                await decided(jobs, AGREEMENT, LIQUIDITY)
                assert (await jobs.get(job))["state"] == "running"
            return seen

    jobs.book = LateNews()  # ty: ignore
    await jobs.work()
    assert has_decided
    assert (await jobs.latest(AGREEMENT)).revision == 2
    events = (await jobs.get(f"{job}/events"))["events"]
    assert "a person has decided meanwhile" in str(events)


# --- Who and when -----------------------------------------------------------------------


async def test_only_an_approver_can_decide_or_renew(jobs: JobDesk) -> None:
    await proposed(jobs)
    agreement = await jobs.latest(AGREEMENT)
    refused = await jobs.decide(agreement, person="Alice")
    assert (refused.status_code, refused.json()["detail"]) == (403, "Alice can't approve.")
    renew = f"/change-sets/{agreement.change_set_id}/renew"
    assert (await jobs.request("POST", renew, person="Alice")).status_code == 403
    assert await jobs.desk.count("desk.decisions") == 0
    assert await count_written(jobs) == 0


async def test_an_approver_cant_decide_on_their_own_job(jobs: JobDesk) -> None:
    """Zoe has both roles."""
    response = await jobs.request(
        "POST", "/jobs", person="Zoe", json={"loan_id": LOAN}, headers={"Idempotency-Key": "zoe"}
    )
    assert response.status_code == 202
    await jobs.work()
    agreement = await jobs.latest(AGREEMENT)
    shown = await jobs.request("GET", f"/change-sets/{agreement.change_set_id}", person="Zoe")
    assert shown.json()["can_decide"] is False
    assert "someone else has to decide" in shown.json()["why_not"]
    refused = await jobs.decide(agreement, person="Zoe")
    assert (refused.status_code, refused.json()["code"]) == (403, "self_approval")
    assert await count_written(jobs) == 0
    assert (await jobs.decide(agreement)).status_code == 200


@pytest.mark.parametrize("ends", ["cancelled", "failed"])
async def test_nobody_can_decide_once_the_job_has_ended(jobs: JobDesk, ends: str) -> None:
    if ends == "failed":
        real = jobs.agent

        class Fails:
            async def work_on(self, task, *rest: object, **options: object) -> str:
                if task.filing.document_id == SECOND:
                    raise AgentStopped("It can't go on.")
                return await real.work_on(task, *rest, **options)  # ty: ignore

        jobs.agent = Fails()
        job = await jobs.started()
        await jobs.work()
    else:
        job = await proposed(jobs)
        await jobs.post(f"{job}/cancel")  # its proposals are taken back a moment later
    assert (await jobs.get(job))["state"] == ends
    agreement = await jobs.latest(AGREEMENT)
    assert agreement.status == "pending"
    for path in ("decision", "renew"):
        refused = (
            await jobs.decide(agreement)
            if path == "decision"
            else await jobs.request(
                "POST", f"/change-sets/{agreement.change_set_id}/renew", person="Bob"
            )
        )
        assert (refused.status_code, refused.json()["code"]) == (409, "job_ended")
    shown = await jobs.get(f"/change-sets/{agreement.change_set_id}")
    assert ends in shown["why_not"]
    assert await count_written(jobs) == 0


async def test_two_people_decide_at_once_and_one_wins(jobs: JobDesk) -> None:
    await proposed(jobs)
    agreement = await jobs.latest(AGREEMENT)
    for person in ("Bob", "Dana"):  # so that both have a session already
        await jobs.request("GET", "/change-sets", person=person)
    both = await asyncio.gather(
        jobs.decide(agreement, person="Bob"), jobs.decide(agreement, LIQUIDITY, person="Dana")
    )
    assert sorted(answer.status_code for answer in both) == [200, 409]
    (lost,) = [answer.json() for answer in both if answer.status_code == 409]
    assert lost["code"] == "already_decided"
    (won,) = [answer.json() for answer in both if answer.status_code == 200]
    now = await jobs.latest(AGREEMENT)
    assert now.decided_by_name == won["decided_by_name"]
    assert await count_written(jobs) == (3 if now.decided_by_name == "Bob" else 2)
    outcomes = await jobs.desk.rows("SELECT outcome FROM desk.decisions ORDER BY outcome")
    assert [row["outcome"] for row in outcomes] == ["recorded", "refused"]


async def test_the_same_decision_sent_twice_is_one(jobs: JobDesk) -> None:
    await proposed(jobs)
    agreement = await jobs.latest(AGREEMENT)
    await jobs.request("GET", "/change-sets", person="Bob")
    answers = await asyncio.gather(*(jobs.decide(agreement, LIQUIDITY) for _ in range(4)))
    assert [answer.status_code for answer in answers] == [200] * 4
    assert len({answer.text for answer in answers}) == 1
    assert await jobs.desk.count("desk.decisions") == 1
    assert await count_written(jobs) == 2
    assert len(await jobs.queued()) == 1
    changed = await jobs.decide(agreement)
    assert (changed.status_code, changed.json()["code"]) == (409, "already_decided")


async def test_a_changed_or_unknown_proposal_is_refused(jobs: JobDesk) -> None:
    await proposed(jobs)
    agreement = await jobs.latest(AGREEMENT)
    other = agreement.model_copy(update={"payload_sha256": "0" * 64})
    refused = await jobs.decide(other)
    assert (refused.status_code, refused.json()["code"]) == (409, "payload_changed")
    nowhere = agreement.model_copy(update={"change_set_id": UUID(int=7)})
    assert (await jobs.decide(nowhere)).status_code == 404
    assert (await jobs.request("GET", f"/change-sets/{UUID(int=7)}")).status_code == 404


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"reject_reason": "a\0b", "is_approved": False}, 422),
        ({"reject_reason": "x" * 2001, "is_approved": False}, 422),
        ({"reject_reason": "  ", "is_approved": False}, 422),
        ({"effective_from": "0001-01-01"}, 422),
        ({"effective_from": "9999-12-31"}, 422),
        ({"change_id": str(UUID(int=7))}, 422),
        ({"is_approved": "maybe"}, 422),
        ({"status": "applied"}, 422),
    ],
)
async def test_an_answer_that_makes_no_sense_changes_nothing(
    jobs: JobDesk, change: dict, status: int
) -> None:
    await proposed(jobs)
    agreement = await jobs.latest(AGREEMENT)
    lines = [{"change_id": str(line.change_id), "is_approved": True} for line in agreement.lines]
    lines[0] = lines[0] | change
    answer = await jobs.request(
        "POST",
        f"/change-sets/{agreement.change_set_id}/decision",
        person="Bob",
        json={"payload_sha256": agreement.payload_sha256, "lines": lines},
    )
    assert answer.status_code == status, answer.text
    assert await count_written(jobs) == 0
    assert (await jobs.decide(agreement)).status_code == 200  # and a good one still works


# --- When something in between isn't there ----------------------------------------------


class Away:
    """A loan book that can't be reached, or that answers with an error."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def decide_change_set(self, actor: object, decision: Decision) -> DecisionResult:
        raise self._error


async def deliver_all(jobs: JobDesk, book: object, *, waits: dt.timedelta = NOW) -> None:
    async def books(_: StoredDecision) -> ApprovalBook:
        if isinstance(book, Exception):
            raise book
        return book  # ty: ignore

    await Deliverer(jobs.api_engine, jobs.queue, books, left_alone_for=waits).deliver_all()


async def store_while_away(jobs: JobDesk, *rejected: int) -> None:
    """Bob decides while the loan book is away."""
    real = jobs.desk.loan_book

    class Reads(Away):
        get_change_sets = real.get_change_sets

    jobs.desk.loan_book = Reads(ServerUnreachable("It is away."))  # ty: ignore
    agreement = (await real.get_change_sets(LOAN))[0]
    try:
        answer = await jobs.decide(agreement, *rejected)
        assert answer.status_code == 202, answer.text
        assert "is stored, and will be recorded" in answer.json()["detail"]
        shown = await jobs.request("GET", f"/change-sets/{agreement.change_set_id}", person="Bob")
        assert shown.json()["can_decide"] is False
        assert [w["decided_by"] for w in shown.json()["on_their_way"]] == ["Bob"]
    finally:
        jobs.desk.loan_book = real


async def test_a_decision_is_kept_while_the_loan_book_is_away(jobs: JobDesk) -> None:
    job = await proposed(jobs)
    await store_while_away(jobs, LIQUIDITY)
    assert await count_written(jobs) == 0
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    await deliver_all(jobs, jobs.desk.loan_book, waits=dt.timedelta(minutes=1))  # not yet
    assert await count_written(jobs) == 0
    await deliver_all(jobs, jobs.desk.loan_book)
    assert await count_written(jobs) == 2
    assert (await jobs.get(job))["state"] == "queued"
    assert await on_their_way(jobs.api_engine) == []


async def test_it_counts_even_if_the_proposal_has_expired_when_it_gets_there(
    jobs: JobDesk,
) -> None:
    await proposed(jobs)
    await store_while_away(jobs)
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE loanbook.change_sets SET expires_at = now() WHERE document_id = '"
            + AGREEMENT
            + "'"
        )
    assert (await jobs.latest(AGREEMENT)).status == "expired"
    await deliver_all(jobs, jobs.desk.loan_book)
    assert await count_written(jobs) == 3


async def test_the_loan_book_had_recorded_it_and_only_the_answer_got_lost(jobs: JobDesk) -> None:
    job = await proposed(jobs)
    await store_while_away(jobs, LIQUIDITY)
    (stored,) = await on_their_way(jobs.api_engine)
    sent = stored.decision.model_copy(update={"stored_at": stored.stored_at})
    await jobs.desk.loan_book.decide_change_set(stored.person, sent)
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    await asyncio.gather(*(deliver_all(jobs, jobs.desk.loan_book) for _ in range(3)))
    assert await count_written(jobs) == 2
    assert (await jobs.kinds(job)).count("filing_decided") == 1
    assert len(await jobs.queued()) == 1


async def test_it_waits_for_bob_to_sign_in_again(jobs: JobDesk) -> None:
    await proposed(jobs)
    await store_while_away(jobs)
    await deliver_all(jobs, SignInNeeded("Bob has to sign in again."))
    (stored,) = await on_their_way(jobs.api_engine)
    assert stored.problem == "Bob has to sign in again."
    await deliver_all(jobs, jobs.desk.loan_book)
    assert await count_written(jobs) == 3


@pytest.mark.parametrize(
    "error", [RoleMissing("Bob isn't an approver any more."), Refused("expired", "Too late.")]
)
async def test_a_stored_decision_that_is_refused_is_done_with_and_bob_hears_of_it(
    jobs: JobDesk, error: Exception
) -> None:
    job = await proposed(jobs)
    await store_while_away(jobs)
    await deliver_all(jobs, Away(error))
    assert await on_their_way(jobs.api_engine) == []
    agreement = await jobs.latest(AGREEMENT)
    path = f"/change-sets/{agreement.change_set_id}"
    assert (await jobs.request("GET", path, person="Bob")).json()["not_recorded"] == str(error)
    assert (await jobs.request("GET", path, person="Dana")).json()["not_recorded"] is None
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert (await jobs.decide(agreement)).status_code == 200  # he can try again


async def test_an_error_that_stays_isnt_tried_for_ever(jobs: JobDesk) -> None:
    await proposed(jobs)
    await store_while_away(jobs)
    broken = Away(ToolCallFailed("The loan book says: no such column."))
    await deliver_all(jobs, broken)
    assert len(await on_their_way(jobs.api_engine)) == 1
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE desk.decisions SET stored_at = stored_at - interval '11 minutes'"
        )
    await deliver_all(jobs, Away(ServerUnreachable("It is away.")))
    assert len(await on_their_way(jobs.api_engine)) == 1  # one that is only away comes back
    await deliver_all(jobs, broken)
    assert await on_their_way(jobs.api_engine) == []


async def test_one_that_cant_be_delivered_doesnt_hold_up_the_others(jobs: JobDesk) -> None:
    await proposed(jobs)
    await store_while_away(jobs)
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO desk.decisions (decision_id, loan_id, document_id, change_set_id, job_id, "
            "subject, name, session_key, decision, decision_sha256, stored_at) "
            "SELECT uuidv7(), loan_id, document_id, change_set_id, job_id, 'id-of-dana', 'Dana', "
            "session_key, decision, repeat('0', 64), stored_at - interval '1 minute' "
            "FROM desk.decisions"
        )
    real = jobs.desk.loan_book

    class NotForDana:
        async def decide_change_set(self, actor, decision: Decision) -> DecisionResult:
            if actor.name == "Dana":
                raise ValueError("Something that nobody thought of.")
            return await real.decide_change_set(actor, decision)

    await deliver_all(jobs, NotForDana())
    assert await count_written(jobs) == 3
