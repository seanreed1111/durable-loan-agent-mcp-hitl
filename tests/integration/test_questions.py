"""What the agent asks, who can answer it, and what the answer sets off.

The agent here follows its script straight on the loan book. The pages and the real agent loop are
in ``test_questions_in_the_browser.py``.
"""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from loan_desk.agent.scripted import Script
from loan_desk.jobs import worker as module
from loan_desk.jobs.questions import MOST_QUESTIONS, Passage, Question, QuestionKind
from loan_desk.jobs.states import WaitingFor
from loan_desk.loan_file import LoanFile
from loan_desk.ports import CannotAsk, Checkpoint, NotFinished
from tests.direct_agent import DirectAgent
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, FERRY, ROOT, both_scripts, ferry_loan

pytestmark = pytest.mark.integration

AGREEMENT, WAIVER, AMENDMENT = "loan-agreement", "waiver-letter", "amendment-agreement"


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as jobs:
        await jobs.add_ferry_loan()
        yield jobs


async def asked(jobs: JobDesk) -> tuple[str, Any]:
    """A job that has gone as far as it can, and its question."""
    job = await jobs.started(FERRY)
    await jobs.work()
    (question,) = await jobs.questions()
    return job, question


async def states(jobs: JobDesk, job: str) -> list[str]:
    return [filing["state"] for filing in (await jobs.get(job))["filings"]]


async def approve(jobs: JobDesk, *filings: str) -> None:
    for filing in filings:
        decided = await jobs.decide(await jobs.latest(filing, FERRY))
        assert decided.status_code == 200, decided.text


def with_one_more(tmp_path: Path, **changes: Any) -> LoanFile:
    """The loan, with a filing that came later."""
    loan = ferry_loan()
    last = loan.filings[-1]
    path = tmp_path / "second-amendment.htm"
    path.write_text(
        "<html><body><h1>SECOND AMENDMENT</h1><h2 id='1'>Section 1. Nothing</h2>"
        "<p>The notice address of the Lender is changed.</p></body></html>"
    )
    more = last.model_copy(update={"document_id": "amendment-1", "path": path, **changes})
    return loan.model_copy(update={"filings": (*loan.filings, more)})


# --- What the phase is for --------------------------------------------------------------


async def test_a_conflicting_date_leads_to_a_form_an_answer_and_a_finished_job(
    jobs: JobDesk,
) -> None:
    job, question = await asked(jobs)
    now = await jobs.get(job)
    # The agent has gone on with the filing after it.
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval", "question"])
    assert await states(jobs, job) == ["submitted", "waits_for_answer", "submitted"]
    assert now["open_questions"] == [{"form_id": question["form_id"], "document_id": WAIVER}]
    assert question["kind"] == "conflicting_sources"
    assert [p["quote"] for p in question["passages"]] == [
        '"Waiver Effective Date" means November 10, 2023.',
        "the Waiver Effective Date is November 13, 2023.",
    ]
    assert (question["can_answer"], question["why_not"]) == (True, None)
    early = await jobs.latest(AMENDMENT, FERRY)
    assert [line.status for line in early.lines] == ["pending", "pending"]

    answered = await jobs.answer(question["form_id"], "passage_2", "The bank says so too.")
    assert answered.status_code == 200, answered.text
    assert answered.json()["state"] == "answered"
    assert (await jobs.get(job))["state"] == "queued"
    await jobs.work()  # nobody has resumed it

    assert isinstance(jobs.agent, DirectAgent)
    about = [told for told in jobs.agent.told if f"{WAIVER}, conflicting_sources" in told]
    assert "go by this one" in about[0]
    assert "<filing>the Waiver Effective Date is November 13, 2023.</filing>" in about[0]
    assert "The person's note: The bank says so too." in about[0]
    waiver = await jobs.latest(WAIVER, FERRY)
    assert [str(line.effective_from) for line in waiver.lines] == ["2023-11-13"]
    # The amendment had built on the amount before the waiver. Now it builds on the waiver's.
    again = await jobs.latest(AMENDMENT, FERRY)
    assert again.revision == 2
    amounts = {line.term_key: line for line in again.lines}
    assert amounts["minimum_liquidity"].base_change_id == waiver.lines[0].change_id
    assert "maturity_date" in amounts

    now = await jobs.get(job)
    assert (now["waiting_for"], now["open_questions"]) == (["approval"], [])
    await approve(jobs, AGREEMENT, WAIVER, AMENDMENT)
    await jobs.work()
    now = await jobs.get(job)
    assert (now["state"], now["not_written"]) == ("succeeded", [])
    kinds = await jobs.kinds(job)
    assert [k for k in kinds if k.startswith("question")] == ["question_asked", "question_answered"]


async def test_an_open_question_holds_back_only_its_own_filing(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    await approve(jobs, AGREEMENT)
    held = await jobs.decide(await jobs.latest(AMENDMENT, FERRY))
    assert held.status_code == 409
    amendment = await jobs.latest(AMENDMENT, FERRY)
    shown = (
        await jobs.request("GET", f"/change-sets/{amendment.change_set_id}", person="Bob")
    ).json()
    assert shown["why_not"] == (
        "Filings are decided oldest first, and waiver-letter isn't settled yet. It waits until an "
        "analyst has answered the agent's question about it."
    )
    await jobs.work()
    now = await jobs.get(job)
    assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval", "question"])
    await jobs.answer(question["form_id"], "passage_1")
    await jobs.work()
    await approve(jobs, WAIVER, AMENDMENT)
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"


async def test_neither_passage_is_an_answer_too(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    bare = await jobs.answer(question["form_id"], "none_of_these")
    assert (bare.status_code, "needs a note" in bare.text) == (422, True)
    sent = await jobs.answer(question["form_id"], "none_of_these", "It was November 15.")
    assert sent.status_code == 200
    await jobs.work()
    waiver = await jobs.latest(WAIVER, FERRY)
    assert waiver.lines[0].is_conditional  # so the approver gives the day
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


# --- Later jobs -------------------------------------------------------------------------


async def test_a_second_job_reads_only_the_new_filing_and_knows_the_earlier_answer(
    jobs: JobDesk, tmp_path: Path
) -> None:
    job, question = await asked(jobs)
    await jobs.answer(question["form_id"], "passage_2", "As the bank wrote.")
    await jobs.work()
    await approve(jobs, AGREEMENT, WAIVER, AMENDMENT)
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"

    # "amendment-1" is also a filing of the tiny loan, for which the script has other changes.
    await jobs.add_ferry_loan(with_one_more(tmp_path))
    seen = _ReadsOnly(jobs)
    jobs.agent = seen
    second = await jobs.started(FERRY)
    await jobs.work()
    assert (await jobs.get(second))["state"] == "succeeded"
    assert [filing["document_id"] for filing in (await jobs.get(second))["filings"]] == [
        "amendment-1"
    ]
    (told,) = seen.told
    assert "waiver-letter: settled by another job" in told
    assert "go by this one" in told
    assert "As the bank wrote." in told


class _ReadsOnly(DirectAgent):
    """Finds nothing to change in any filing."""

    def __init__(self, jobs: JobDesk) -> None:
        super().__init__(_script(), jobs.desk.loan_book)
        for name, filing in self._script.items():
            self._script[name] = filing.model_copy(update={"lines": (), "question": None})


def _script() -> Script:
    return Script(filings=tuple(f for script in both_scripts() for f in script.filings))


async def test_an_answer_outlives_a_job_that_was_cancelled_after_it(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    await jobs.answer(question["form_id"], "passage_1")
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    second = await jobs.started(FERRY)
    await jobs.work()
    assert (await jobs.get(second))["waiting_for"] == ["approval"]  # and nobody is asked again
    assert await jobs.questions() == []
    waiver = await jobs.latest(WAIVER, FERRY)
    assert str(waiver.lines[0].effective_from) == "2023-11-10"


async def test_an_answer_is_for_one_loan(jobs: JobDesk) -> None:
    """Another loan with the same filings, word for word, has to ask for itself."""
    _, question = await asked(jobs)
    ferry = ferry_loan()
    other = ferry.model_copy(
        update={"loan": ferry.loan.model_copy(update={"loan_id": "other-ferry"})}
    )
    await jobs.add_ferry_loan(other)
    await jobs.answer(question["form_id"], "passage_1", "Only for the ferry loan.")
    await jobs.work()
    assert isinstance(jobs.agent, DirectAgent)
    jobs.agent.told.clear()
    second = await jobs.started("other-ferry")
    await jobs.work()
    assert (await jobs.get(second))["waiting_for"] == ["approval", "question"]
    (again,) = await jobs.questions()
    assert (again["loan_id"], again["job_id"]) == ("other-ferry", second.removeprefix("/jobs/"))
    assert jobs.agent.told
    assert not any("Only for the ferry loan" in told for told in jobs.agent.told)


async def test_an_answer_about_words_that_a_filing_no_longer_has_isnt_used(jobs: JobDesk) -> None:
    """A newer parser can read the same file differently. Then a person has to look again."""
    job, question = await asked(jobs)
    await jobs.answer(question["form_id"], "passage_2")
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    async with jobs.desk.owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE filings.blocks SET runs = CAST(replace(CAST(runs AS text), "
                "'November 13', 'November 14') AS jsonb) WHERE loan_id = :loan_id"
            ),
            {"loan_id": FERRY},
        )
    assert isinstance(jobs.agent, DirectAgent)
    jobs.agent.told.clear()
    await jobs.started(FERRY)
    await jobs.work()
    assert jobs.agent.told
    assert not any("people have answered" in told for told in jobs.agent.told)


# --- Who can answer, and when -----------------------------------------------------------


async def test_everybody_reads_a_question_and_only_an_analyst_answers_it(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    (as_bob,) = await jobs.questions(person="Bob")
    assert as_bob["can_answer"] is False
    assert "role analyst" in as_bob["why_not"]
    refused = await jobs.answer(question["form_id"], "passage_1", person="Bob")
    assert refused.status_code == 403
    assert (await jobs.questions())[0]["state"] == "open"
    # Zoe is an analyst who didn't start the job.
    assert (await jobs.answer(question["form_id"], "passage_1", person="Zoe")).status_code == 200
    (done,) = await jobs.questions("answered")
    assert (done["answered_by"], done["answered_by_id"]) == ("Zoe", "id-of-zoe")
    events = (await jobs.get(f"{job}/events"))["events"]
    (event,) = [e for e in events if e["kind"] == "question_answered"]
    assert event["details"]["answered_by"] == "Zoe"


async def test_an_answer_sent_twice_is_one_answer_and_another_one_is_refused(
    jobs: JobDesk,
) -> None:
    job, question = await asked(jobs)
    form_id = question["form_id"]
    both = await asyncio.gather(*(jobs.answer(form_id, "passage_2", "Yes.") for _ in range(4)))
    assert [r.status_code for r in both] == [200] * 4
    assert (await jobs.kinds(job)).count("question_answered") == 1
    assert len(await jobs.queued()) == 1
    for other in (
        await jobs.answer(form_id, "passage_1", "Yes."),
        await jobs.answer(form_id, "passage_2"),
        await jobs.answer(form_id, "passage_2", "Yes.", person="Zoe"),
    ):
        assert other.status_code == 409
        assert other.json()["detail"] == "Alice has answered this already."
    await jobs.work()
    assert (await jobs.answer(form_id, "passage_2", "Yes.")).status_code == 200  # much later
    assert await jobs.queued() == []


async def test_of_two_people_who_answer_at_once_one_counts(jobs: JobDesk) -> None:
    _, question = await asked(jobs)
    answers = await asyncio.gather(
        jobs.answer(question["form_id"], "passage_1"),
        jobs.answer(question["form_id"], "passage_2", person="Zoe"),
    )
    assert sorted(r.status_code for r in answers) == [200, 409]
    (done,) = await jobs.questions("answered")
    won = next(r for r in answers if r.status_code == 200).json()
    assert done["answer"] == won["answer"]


async def test_a_cancelled_job_wants_no_answer(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    await jobs.post(f"{job}/cancel")
    late = await jobs.answer(question["form_id"], "passage_1")
    assert late.status_code == 409
    assert late.json()["detail"] == (
        "Nobody has to answer this any more. The job that asked it was cancelled."
    )
    await jobs.work()
    assert (await jobs.get(job))["state"] == "cancelled"
    assert (await jobs.get(job))["open_questions"] == []
    assert await jobs.questions() == []
    # The next job asks again, because nobody has answered.
    await asked(jobs)


async def fail(jobs: JobDesk) -> None:
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE desk.jobs SET state = 'failed', waiting_for = '{}', problem = 'A test.'"
        )


async def test_a_failed_job_takes_an_answer_once_it_is_resumed(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    await fail(jobs)
    early = await jobs.answer(question["form_id"], "passage_1")
    assert early.status_code == 409
    assert "Alice has to resume it first" in early.json()["detail"]
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval", "question"]
    assert (await jobs.answer(question["form_id"], "passage_1")).status_code == 200
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


async def asked_by_two_jobs(jobs: JobDesk) -> tuple[str, Any]:
    """A job that failed with an open question. The job after it asked the same, was told to go by
    the first passage, and is cancelled."""
    job, question = await asked(jobs)
    await fail(jobs)
    second = await jobs.started(FERRY)
    await jobs.work()
    (theirs,) = [q for q in await jobs.questions() if q["can_answer"]]
    assert theirs["form_id"] != question["form_id"]
    await jobs.answer(theirs["form_id"], "passage_1")
    await jobs.work()
    await jobs.post(f"{second}/cancel")
    await jobs.work()
    return job, question


async def test_nobody_answers_again_what_another_job_has_asked_since(jobs: JobDesk) -> None:
    job, question = await asked_by_two_jobs(jobs)
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    (line,) = (await jobs.latest(WAIVER, FERRY)).lines
    assert str(line.effective_from) == "2023-11-10"
    late = await jobs.answer(question["form_id"], "passage_2")
    assert late.status_code == 409
    assert "Another job asked the same, and got an answer." in late.json()["detail"]


async def test_of_two_answers_to_the_same_question_the_newer_one_counts(jobs: JobDesk) -> None:
    job, question = await asked_by_two_jobs(jobs)
    await jobs.post(f"{job}/resume")
    # Before a worker has looked. The older question now has the newer answer.
    assert (await jobs.answer(question["form_id"], "passage_2")).status_code == 200
    await jobs.work()
    assert isinstance(jobs.agent, DirectAgent)
    assert jobs.agent.told[-1].count("go by this one") == 1
    (line,) = (await jobs.latest(WAIVER, FERRY)).lines
    assert str(line.effective_from) == "2023-11-13"


@pytest.mark.parametrize("reason", ["sign_in", "spend_limit"])
async def test_an_answer_waits_for_a_job_that_waits_for_something_else(
    jobs: JobDesk, reason: WaitingFor
) -> None:
    """The answer is taken, and the job goes on when it can."""
    job, question = await asked(jobs)
    async with jobs.desk.owner.begin() as conn:
        await conn.execute(
            text("UPDATE desk.jobs SET waiting_for = CAST(:reason AS text[])"),
            {"reason": [reason]},
        )
    assert (await jobs.answer(question["form_id"], "passage_1")).status_code == 200
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert await jobs.queued() == []
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


@pytest.mark.parametrize(
    "sent",
    [
        {"choice": "passage_3"},
        {"choice": "we_have_it"},
        {"choice": ""},
        {},
        {"choice": "passage_1", "note": "x" * 501},
        {"choice": "passage_1", "note": "a\0b"},
        {"choice": "passage_1", "answered_by": "id-of-bob"},
        {"choice": ["passage_1"]},
    ],
)
async def test_something_that_isnt_an_answer_is_refused(
    jobs: JobDesk, sent: dict[str, object]
) -> None:
    _, question = await asked(jobs)
    refused = await jobs.post(f"/forms/{question['form_id']}/answer", json=sent)
    assert refused.status_code == 422
    assert len(await jobs.questions()) == 1


async def test_there_is_no_such_question(jobs: JobDesk) -> None:
    for path in (f"/forms/{uuid4()}", f"/questions/{uuid4()}"):
        assert (await jobs.request("GET", path)).status_code in (404, 303)
    assert (await jobs.answer(str(uuid4()), "passage_1")).status_code == 404


# --- The worker and the answer at the same moment ---------------------------------------


class _Pausing(DirectAgent):
    """Stops before one filing until the test lets it go on."""

    def __init__(self, jobs: JobDesk, document_id: str) -> None:
        super().__init__(_script(), jobs.desk.loan_book)
        self.at, self.reached, self.go_on = document_id, asyncio.Event(), asyncio.Event()

    async def work_on(self, task: Any, *args: Any, **options: Any) -> str:
        if task.filing.document_id == self.at:
            self.reached.set()
            await self.go_on.wait()
        return await super().work_on(task, *args, **options)


async def test_an_answer_that_comes_while_the_agent_is_at_work_isnt_missed(jobs: JobDesk) -> None:
    agent = jobs.agent = _Pausing(jobs, AMENDMENT)
    job = await jobs.started(FERRY)
    async with jobs.working():
        await asyncio.wait_for(agent.reached.wait(), 20)
        (question,) = await jobs.questions()
        assert (await jobs.answer(question["form_id"], "passage_2")).status_code == 200
        assert (await jobs.get(job))["state"] == "running"
        agent.go_on.set()
        now = await jobs.until(job, "waiting_for_person", "failed")
    assert now["waiting_for"] == ["approval"]
    assert await states(jobs, job) == ["submitted"] * 3


async def test_an_answer_just_before_the_worker_leaves_the_job_isnt_missed(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the worker's last look at the filings and its leaving the job."""
    real = module.FilingLoop.run

    async def run(self: Any, *args: Any) -> Any:
        gone_through = await real(self, *args)
        for question in await jobs.questions():
            assert gone_through.has_open_question
            assert (await jobs.answer(question["form_id"], "passage_1")).status_code == 200
        return gone_through

    monkeypatch.setattr(module.FilingLoop, "run", run)
    job = await jobs.started(FERRY)
    await jobs.work()
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    events = (await jobs.get(f"{job}/events"))["events"]
    assert "a person has answered meanwhile" in [e["details"].get("reason") for e in events]


async def test_a_worker_that_was_replaced_cant_ask(jobs: JobDesk) -> None:
    """As after a pause: its run is an old one by the time it asks."""

    class Late(DirectAgent):
        async def ask(self, checkpoint: Checkpoint, document_id: str, question: Question) -> str:
            async with jobs.desk.owner.begin() as conn:
                await conn.exec_driver_sql("UPDATE desk.jobs SET lease_epoch = lease_epoch + 1")
            return await super().ask(checkpoint, document_id, question)

    jobs.agent = Late(_script(), jobs.desk.loan_book)
    await jobs.started(FERRY)
    await jobs.work()
    assert await jobs.desk.count("desk.forms") == 0


async def test_a_lost_worker_leaves_the_question_and_the_answer_standing(jobs: JobDesk) -> None:
    """It dies while it goes on with another filing. The answer comes before anybody notices."""
    agent = jobs.agent = _Pausing(jobs, AMENDMENT)
    job = await jobs.started(FERRY)
    async with jobs.working() as task:
        await asyncio.wait_for(agent.reached.wait(), 20)
        (question,) = await jobs.questions()
        assert (await jobs.answer(question["form_id"], "passage_2")).status_code == 200
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    agent.go_on.set()
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    waiver = await jobs.latest(WAIVER, FERRY)
    assert str(waiver.lines[0].effective_from) == "2023-11-13"


# --- What the agent can ask -------------------------------------------------------------


class _Asks(DirectAgent):
    """Does something of its own at the waiver letter."""

    def __init__(self, jobs: JobDesk, *questions: Question, goes_on: bool = False) -> None:
        super().__init__(_script(), jobs.desk.loan_book)
        self.questions, self.goes_on = list(questions), goes_on
        self.heard: list[str] = []

    async def ask(self, checkpoint: Checkpoint, document_id: str, question: Question) -> str:
        for each in self.questions:
            try:
                self.heard.append(await checkpoint.ask_person(document_id, each))
            except CannotAsk as refused:
                self.heard.append(str(refused))
        try:
            await checkpoint.finish_filing(document_id)
        except NotFinished as refused:
            self.heard.append(str(refused))
        return "I have asked."


def passage(quote: str, section_id: str = "2", document_id: str = WAIVER) -> Passage:
    return Passage(document_id=document_id, section_id=section_id, quote=quote)


DATE = passage('"Waiver Effective Date" means November 10, 2023.')


@pytest.mark.parametrize(
    "wrong",
    [
        passage('"Waiver Effective Date" means November 11, 2023.'),
        passage(DATE.quote, section_id="3"),
        passage(DATE.quote, section_id="no-such-section"),
        passage(DATE.quote, document_id="no-such-filing"),
        passage('"Maturity Date" means, for the Initial Term Loan, January 16, 2028.', "1", "x"),
        passage(
            '"Maturity Date" means, for the Initial Term Loan, January 16, 2027.',
            "1.1",
            "credit-agreement",  # of the tiny loan
        ),
    ],
)
async def test_a_question_can_only_show_words_that_are_in_the_loans_filings(
    jobs: JobDesk, wrong: Passage
) -> None:
    jobs.max_attempts = 1
    agent = jobs.agent = _Asks(
        jobs, Question(kind="missing_document", passages=(wrong,), why="It matters.")
    )
    job = await jobs.started(FERRY)
    await jobs.work()
    assert "doesn't say" in agent.heard[0]
    assert await jobs.desk.count("desk.forms") == 0
    assert (await jobs.get(job))["state"] == "failed"  # it gave up on the filing


async def test_one_question_at_a_time_and_not_for_ever(jobs: JobDesk) -> None:
    def about(words: str) -> Question:
        return Question(kind="missing_document", passages=(passage(words),), why="It matters.")

    first, second = about(DATE.quote), about('"Waiver Effective Date" means')
    agent = jobs.agent = _Asks(jobs, first, first, second)
    job = await jobs.started(FERRY)
    await jobs.work()
    assert agent.heard[0] == agent.heard[1]  # the same question again is the same question
    assert "waits for the answer to another question" in agent.heard[2]
    assert "isn't done" in agent.heard[3]
    (form,) = await jobs.questions()

    words = DATE.quote.split()
    for number in range(1, MOST_QUESTIONS + 1):
        agent.heard.clear()
        agent.questions = [first, about(" ".join(words[: number + 3]))]
        await jobs.answer(form["form_id"], "we_have_it")
        await jobs.work()
        if number < MOST_QUESTIONS:
            assert agent.heard[0].startswith("A person has answered this before")
            (form,) = await jobs.questions()
    assert f"You have asked {MOST_QUESTIONS} questions" in agent.heard[1]
    assert await jobs.desk.count("desk.forms") == MOST_QUESTIONS
    now = await jobs.get(job)
    assert now["state"] == "failed"
    assert "waiver-letter" in now["problem"]


async def test_the_same_passages_in_another_order_are_the_same_question(jobs: JobDesk) -> None:
    assert isinstance(jobs.agent, DirectAgent)
    question = jobs.agent._script[WAIVER].question
    assert question is not None
    turned = question.model_copy(update={"passages": question.passages[::-1]})
    agent = jobs.agent = _Asks(jobs, question, turned)
    await jobs.started(FERRY)
    await jobs.work()
    assert agent.heard[0] == agent.heard[1]
    (form,) = await jobs.questions()
    await jobs.answer(form["form_id"], "passage_2")
    agent.heard.clear()
    agent.questions = [turned]
    agent._script[WAIVER] = agent._script[WAIVER].model_copy(
        update={"question": question.model_copy(update={"kind": "missing_document"})}
    )  # so that it asks though it has the answer
    await jobs.work()
    # The answer is about the passages as they were shown, whatever the order is now.
    assert "go by this one. Section 3 of waiver-letter" in agent.heard[0]


async def test_an_answer_within_the_same_try_doesnt_let_the_agent_go_on(jobs: JobDesk) -> None:
    heard: list[str | None] = []

    class Hurried(DirectAgent):
        async def ask(self, checkpoint: Checkpoint, document_id: str, question: Question) -> str:
            await checkpoint.ask_person(document_id, question)
            (form,) = await jobs.questions()
            await jobs.answer(form["form_id"], "passage_2")
            heard.append(await checkpoint.ask_person(document_id, question))
            heard.append(await checkpoint.why_not_propose(document_id))
            return "I have asked."

    jobs.agent = Hurried(_script(), jobs.desk.loan_book)
    job = await jobs.started(FERRY)
    await jobs.work()
    assert heard[0] is not None and "Stop, and you get waiver-letter again" in heard[0]
    assert heard[1] is not None and "You have asked a person about waiver-letter" in heard[1]
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


@pytest.mark.parametrize(
    ("kind", "choice", "told"),
    [
        ("missing_document", "we_have_it", "we have the document"),
        ("missing_document", "we_do_not_have_it", "we don't have the document"),
        ("unclear_facility", "facility_2", "it is the facility term."),
    ],
)
async def test_every_kind_of_question_leads_to_a_finished_job(
    jobs: JobDesk, kind: QuestionKind, choice: str, told: str
) -> None:
    question = Question(
        kind=kind,
        passages=(passage("The Lender has received every document", "3"),),
        why="It matters.",
    )
    agent = jobs.agent = DirectAgent(_script(), jobs.desk.loan_book)
    agent._script[WAIVER] = agent._script[WAIVER].model_copy(update={"question": question})
    job, form = await asked(jobs)
    assert form["kind"] == kind
    await jobs.answer(form["form_id"], choice)
    await jobs.work()
    assert any(told in state for state in agent.told)
    assert (
        await jobs.latest(WAIVER, FERRY)
    ).status == "no_changes"  # the script has no line for it
    await approve(jobs, AGREEMENT, AMENDMENT)
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"


async def test_a_person_chooses_from_the_loans_facilities(jobs: JobDesk) -> None:
    jobs.agent = _Asks(
        jobs,
        Question(
            kind="unclear_facility",
            passages=(passage("The Lender has received every document", "3"),),
            why="It matters.",
        ),
    )
    await jobs.started(FERRY)
    await jobs.work()
    (form,) = await jobs.questions()
    assert form["facilities"] == [
        {"facility_id": "all", "name": "Whole loan", "is_proposed": False},
        {"facility_id": "term", "name": "Term Loan", "is_proposed": False},
    ]
    assert [c["value"] for c in form["choices"]] == ["facility_1", "facility_2", "none_of_these"]


async def test_a_filing_that_needs_the_answer_waits_and_doesnt_fail_the_job(jobs: JobDesk) -> None:
    class NeedsTheWaiver(DirectAgent):
        tries = 0

        async def work_on(self, task: Any, *args: Any, **options: Any) -> str:
            is_last = task.filing.document_id == AMENDMENT
            if is_last and "waits for a person's answer" in task.job_state:
                self.tries += 1
                return "I can't do this before the waiver letter."
            return await super().work_on(task, *args, **options)

    agent = jobs.agent = NeedsTheWaiver(_script(), jobs.desk.loan_book)
    jobs.max_attempts = 3
    job, question = await asked(jobs)
    assert (await jobs.get(job))["waiting_for"] == ["approval", "question"]
    assert await states(jobs, job) == ["submitted", "waits_for_answer", "started"]
    assert agent.tries == 2
    await jobs.answer(question["form_id"], "passage_1")
    await jobs.work()
    assert await states(jobs, job) == ["submitted"] * 3
    assert (await jobs.get(job))["filings"][2]["attempts"] == 1


async def test_a_job_that_waits_behind_a_question_can_be_resumed_and_waits_again(
    jobs: JobDesk,
) -> None:
    job, question = await asked(jobs)
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval", "question"]
    (same,) = await jobs.questions()
    assert same["form_id"] == question["form_id"]


async def test_a_filing_that_another_job_has_settled_asks_nothing_any_more(jobs: JobDesk) -> None:
    job, question = await asked(jobs)
    await jobs.desk.loan_book.submit_change_set(ALICE, uuid4(), FERRY, WAIVER, has_no_changes=True)
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    late = await jobs.answer(question["form_id"], "passage_1")
    assert late.status_code == 409
    assert "Another job has settled this filing." in late.json()["detail"]


async def test_a_question_about_a_rejected_line(jobs: JobDesk) -> None:
    """The approver sends a line back, and only then the agent sees that it has to ask."""
    job, question = await asked(jobs)
    await jobs.answer(question["form_id"], "passage_1")
    await jobs.work()
    await approve(jobs, AGREEMENT)
    agent = jobs.agent = _Asks(
        jobs,
        Question(
            kind="missing_document",
            passages=(passage("The Lender has received every document", "3"),),
            why="Which documents?",
        ),
    )
    asks_again = agent._script[WAIVER].model_copy(
        update={"question": agent.questions[0]}  # not answered yet, so the agent asks
    )
    agent._script[WAIVER] = asks_again
    waiver = await jobs.latest(WAIVER, FERRY)
    assert (await jobs.decide(waiver, 0, reason="Ask for the documents.")).status_code == 200
    await jobs.work()
    now = await jobs.get(job)
    assert "question" in now["waiting_for"]
    assert now["filings"][1]["state"] == "waits_for_answer"
    (second,) = await jobs.questions()
    assert (await jobs.answer(second["form_id"], "we_do_not_have_it")).status_code == 200
    await jobs.work()
    assert (await jobs.get(job))["open_questions"] == []


# --- The database -----------------------------------------------------------------------


async def test_the_database_keeps_an_answer_as_it_was_given(jobs: JobDesk) -> None:
    _, question = await asked(jobs)
    await jobs.answer(question["form_id"], "passage_1")
    for engine, change in (
        (jobs.api_engine, 'UPDATE desk.forms SET answer = \'{"choice": "passage_2"}\''),
        (jobs.desk.owner, "UPDATE desk.forms SET answered_by = 'id-of-bob'"),
        (jobs.worker_engine, "UPDATE desk.forms SET state = 'open'"),
    ):
        with pytest.raises(DBAPIError, match="answered and stays as it is"):
            async with engine.begin() as conn:
                await conn.exec_driver_sql(change)


async def test_the_agents_program_cant_answer_its_own_question(jobs: JobDesk) -> None:
    _, question = await asked(jobs)
    form_id = UUID(question["form_id"])
    for change in (
        'UPDATE desk.forms SET answer = \'{"choice": "passage_1"}\'',
        "UPDATE desk.forms SET answered_by = 'id-of-alice'",
        "UPDATE desk.forms SET details = '{}'",
        "DELETE FROM desk.forms",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with jobs.worker_engine.begin() as conn:
                await conn.exec_driver_sql(change)
    with pytest.raises(DBAPIError, match="violates check constraint"):
        async with jobs.worker_engine.begin() as conn:
            await conn.execute(
                text("UPDATE desk.forms SET state = 'answered' WHERE form_id = :id"),
                {"id": form_id},
            )
    for change in ("INSERT INTO desk.forms DEFAULT VALUES", "DELETE FROM desk.forms"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with jobs.api_engine.begin() as conn:
                await conn.exec_driver_sql(change)


def test_the_fixture_is_an_invented_loan() -> None:
    for filing in ferry_loan().filings:
        assert filing.path.resolve().is_relative_to(ROOT / "tests" / "fixtures")
        assert "Invented for this project" in filing.path.read_text()
