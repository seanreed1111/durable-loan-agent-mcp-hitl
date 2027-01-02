"""First looks in the job service: what is kept, what a later run repeats, and what people see. The
agent follows the script straight on the loan book, and the cheaper model is a few lines here."""

import json
import re
from collections.abc import AsyncGenerator
from decimal import Decimal
from uuid import UUID

import pytest

from loan_desk.agent.router import MODEL, router_of
from loan_desk.agent.runner import OutOfCredit, TryFailed
from loan_desk.agent.scripted import Script, read_script
from loan_desk.cli import main
from loan_desk.jobs.filing_loop import Routing
from loan_desk.jobs.usage_show import SAME_AUTHOR, show_usage, usage_of
from loan_desk.loanbook.models import Refused
from loan_desk.ports import FilingTask, FirstLookDesk, FirstLookTask, RunLog
from loan_desk.settings import Settings
from tests.direct_agent import DirectAgent
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import LOAN, TINY_LOAN_SCRIPT

pytestmark = pytest.mark.integration

ON = Settings.model_validate({"uses_model_routing": True, "screen_min_tokens": 1})
FILINGS = ["credit-agreement", "amendment-1", "amendment-2"]


class Screener:
    """Opens every section and finds nothing, unless a test has it fail first."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.first: dict[str, Exception] = {}

    async def look(
        self,
        task: FirstLookTask,
        desk: FirstLookDesk,
        log: RunLog,
        *,
        max_usd: Decimal | None = None,
    ) -> None:
        name = task.filing.document_id
        self.asked.append(name)
        if problem := self.first.pop(name, None):
            raise problem
        for section in task.sections:
            desk.has_read(section.section_id, "current", 1, 1)
        await desk.report([])


class Agent:
    """Notes what it is given, and then follows the script."""

    def __init__(self, jobs: JobDesk) -> None:
        self._real = jobs.agent
        self.tasks: list[FilingTask] = []

    async def work_on(self, task: FilingTask, *others: object, **more: object) -> str:
        self.tasks.append(task)
        return await self._real.work_on(task, *others, **more)  # ty: ignore[invalid-argument-type]


@pytest.fixture
def screener() -> Screener:
    return Screener()


@pytest.fixture
async def jobs(desk: Desk, screener: Screener) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as jobs:
        jobs.routing = Routing(router_of(ON), screener)
        yield jobs


async def outcomes(jobs: JobDesk) -> list[tuple[str, str]]:
    return [
        (row["document_id"], row["outcome"])
        for row in await jobs.desk.rows(
            "SELECT r.document_id, s.outcome FROM desk.screenings s "
            "JOIN desk.model_routes r USING (route_id) ORDER BY r.taken_at"
        )
    ]


async def test_what_was_left_out_is_kept_with_the_route(jobs: JobDesk) -> None:
    job = await jobs.started()
    jobs.agent = agent = Agent(jobs)
    await jobs.work()
    assert await outcomes(jobs) == [(name, "reported") for name in FILINGS]
    rows = await jobs.desk.rows(
        "SELECT passed_on FROM desk.model_routes WHERE step = 'filing' ORDER BY taken_at"
    )
    assert [row["passed_on"]["left_out"] for row in rows] == [
        ["preamble"],
        ["preamble", "2"],
        ["preamble"],
    ]
    for task, row in zip(agent.tasks, rows, strict=True):
        assert task.passed_on is not None
        assert task.passed_on.model_dump(mode="json") == row["passed_on"]
    kinds = await jobs.kinds(job)
    assert kinds.count("first_look_done") == 3


async def test_a_redo_gets_no_first_look_and_no_list(jobs: JobDesk, screener: Screener) -> None:
    await jobs.started()
    await jobs.work()
    jobs.agent = agent = Agent(jobs)
    assert (await jobs.decide(await jobs.latest("credit-agreement"), 0)).status_code == 200
    await jobs.work()
    first = agent.tasks[0]
    assert (first.filing.document_id, first.passed_on) == ("credit-agreement", None)
    assert first.route is not None
    assert (first.route.step, first.route.effort) == ("redo", "high")
    assert screener.asked == FILINGS


async def test_a_spending_limit_in_a_first_look_has_the_job_wait(
    jobs: JobDesk, screener: Screener
) -> None:
    """And then only the first look that it cut off is repeated."""
    screener.first["amendment-1"] = OutOfCredit("The credit is used up.")
    job = await jobs.started()
    await jobs.work()
    waiting = await jobs.get(job)
    assert (waiting["waiting_for"], waiting["problem"]) == (
        ["spend_limit"],
        "The credit is used up.",
    )
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert screener.asked == ["credit-agreement", "amendment-1", "amendment-1", "amendment-2"]
    assert await outcomes(jobs) == [
        ("credit-agreement", "reported"),
        ("amendment-1", "stopped"),
        ("amendment-1", "reported"),
        ("amendment-2", "reported"),
    ]


async def test_a_first_look_has_to_stay_within_the_limits_too(
    jobs: JobDesk, screener: Screener
) -> None:
    jobs.counting_every_model(usd_per_job=Decimal("0.01"))
    job = await jobs.started()
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO desk.model_usage (job_id, document_id, attempt, model_source, model, "
            "started_at, seconds, input_tokens, output_tokens, cache_write_tokens, "
            "cache_read_tokens, usd) SELECT job_id, 'credit-agreement', 1, 'scripted', 'x', now(), "
            "1, 1, 1, 0, 0, 0.02 FROM desk.jobs"
        )
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["spend_limit"]
    assert screener.asked == []


async def test_a_worker_that_skips_checkpoints_forgets_what_was_found(
    jobs: JobDesk, screener: Screener
) -> None:
    """But not that it was cut off, or a filing that brings the worker down would do so for ever."""
    jobs.skips_checkpoints = True
    screener.first["amendment-1"] = RuntimeError("It brings the worker down.")
    job = await jobs.started()
    await jobs.work()
    for _ in range(2):
        screener.first["amendment-1"] = RuntimeError("It brings the worker down.")
        await jobs.post(f"{job}/resume")
        await jobs.work()
    assert screener.asked == ["credit-agreement", "amendment-1"] * 3
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert screener.asked[6:] == ["credit-agreement", "amendment-2"]  # no fourth one


# --- desk usage show --------------------------------------------------------------------


async def _shown(jobs: JobDesk, job: str) -> str:
    said: list[str] = []
    job_id = UUID(job.rpartition("/")[2])
    show_usage(await usage_of(jobs.desk.settings, job_id), said.append)
    return "\n".join(said)


def _flat(shown: str) -> str:
    return re.sub(r"\s+", " ", shown)


async def test_usage_show_has_each_step_with_its_model_and_the_reason(
    jobs: JobDesk, screener: Screener
) -> None:
    screener.first["amendment-2"] = TryFailed("It lost its way.")
    job = await jobs.started()
    assert "No model has worked on it yet." in await _shown(jobs, job)
    await jobs.work()
    shown = await _shown(jobs, job)
    filings = re.split(r"\n\n  (?=\S)", shown)
    assert [part.splitlines()[0] for part in filings[1:4]] == FILINGS
    for part in filings[1:4]:
        flat = _flat(part)
        assert "First look claude-haiku-5-5 at low effort, no reply A long filing, about" in flat
        assert f"Filing {MODEL} at medium effort, no reply" in flat
    assert "Left out: preamble, 2." in filings[2]
    assert "and it failed: It lost its way." in _flat(filings[3])
    assert "The first look didn't work, so the main model reads all of it." in _flat(filings[3])
    flat = _flat(shown)
    assert "without a model Changes 8 of 8 Facilities 1 of 1" in flat
    assert SAME_AUTHOR in flat


async def test_usage_show_says_what_was_never_recorded(jobs: JobDesk) -> None:
    job = await jobs.started()
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO desk.model_usage (job_id, message_id, document_id, attempt, model_source, "
            "model, started_at, seconds, input_tokens, output_tokens, cache_write_tokens, "
            "cache_read_tokens, usd) SELECT job_id, 'm1', 'credit-agreement', 1, 'scripted', "
            "'claude-opus-5-5', now(), 1, 1000, 10, 0, 0, 0.0042 FROM desk.jobs"
        )
    shown = _flat(await _shown(jobs, job))
    assert "Not recorded claude-opus-5-5, 1 reply, 1,000 tokens in and 10 out, $0.0042" in shown
    assert "from before phase 13" in shown
    assert "Nothing is proposed yet." in shown


async def test_usage_show_of_an_unknown_job(desk: Desk) -> None:
    with pytest.raises(Refused, match="There is no job"):
        await usage_of(desk.settings, UUID(int=5))


def test_the_command_wants_a_job(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["usage", "show"])
    assert "--job" in capsys.readouterr().err


async def test_the_api_shows_the_first_look_with_the_proposal(jobs: JobDesk) -> None:
    await jobs.started()
    await jobs.work()
    proposal = await jobs.latest("amendment-1")
    shown = await jobs.get(f"/change-sets/{proposal.change_set_id}")
    assert shown["first_look"] == {
        "model": "claude-haiku-5-5",
        "sections_passed_on": ["1"],
        "sections_left_out": ["preamble", "2"],
        "sections_gone": [],
        "compared_with": None,
    }
    assert LOAN in json.dumps(shown)


async def test_people_see_what_was_left_out_of_a_filing_that_changes_nothing(
    jobs: JobDesk,
) -> None:
    """It has no proposal to decide on, so the job itself has to say so."""
    first, *others = read_script(TINY_LOAN_SCRIPT).filings
    nothing = [filing.model_copy(update={"lines": (), "facilities": ()}) for filing in others]
    jobs.agent = DirectAgent(Script(filings=(first, *nothing)), jobs.desk.loan_book)
    job = await jobs.started()
    await jobs.work()
    shown = await jobs.get(job)
    assert shown["filings"][1]["changes"] == 0
    assert shown["filings"][1]["first_look"]["sections_left_out"] == ["preamble", "2"]
    page = await jobs.request("GET", "/", headers={"Host": "desk.localhost"})
    assert (
        "amendment-1: This filing is long, so a cheaper model (claude-haiku-5-5) and fixed rules "
        "picked the 1 section that the agent was told to read. Left out: preamble, 2."
    ) in page.text
