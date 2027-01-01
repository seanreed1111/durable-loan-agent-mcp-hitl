"""Jobs with the real agent loop: Claude Code, both servers and the real queue. The model is
scripted, and counts towards the spending limits only where a test says so."""

import asyncio
import contextlib
import datetime as dt
from collections.abc import AsyncGenerator, Callable
from decimal import Decimal
from pathlib import Path

import pytest

from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.runner import SdkAgentRunner
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import ApiError, Block, Request, ScriptedApi
from loan_desk.jobs.spend import record_use
from loan_desk.jobs.states import create_job
from loan_desk.mcp_client import McpJobBook
from loan_desk.ports import Checkpoint, FilingTask, ModelUse, RunLog
from tests.integration.agent_support import COMPACT_WINDOW, FAKE_KEY
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, TINY_LOAN_SCRIPT
from tests.support.tokens import sign_ins

pytestmark = pytest.mark.integration


class Model:
    """Follows the script, unless a test has it do something else first."""

    def __init__(self) -> None:
        self.follow = ScriptedModel(read_script(TINY_LOAN_SCRIPT))
        self.instead: Callable[[Request], list[Block] | ApiError | None] = lambda _: None

    def __call__(self, request: Request) -> list[Block] | ApiError:
        return self.instead(request) or self.follow(request)


@pytest.fixture
def model() -> Model:
    return Model()


@pytest.fixture
async def jobs(
    desk: Desk, servers: ServerUrls, model: Model, tmp_path: Path
) -> AsyncGenerator[JobDesk]:
    with ScriptedApi(model) as api_of_model:
        async with open_job_desk(desk) as job_desk:
            connection = ModelConnection(base_url=api_of_model.url, api_key=FAKE_KEY)
            job_desk.agent = SdkAgentRunner(
                connection,
                servers,
                sign_ins,
                working_folder=tmp_path / "agent",
                compact_window=COMPACT_WINDOW,
            )
            job_desk.book = McpJobBook(servers.loan_book, sign_ins(ALICE))
            yield job_desk


async def test_a_job_with_the_real_loop(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    done = await jobs.get(job)
    assert (done["state"], done["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [f["changes"] for f in done["filings"]] == [3, 2, 3]
    assert await jobs.proposals() == ["pending"] * 3

    rows = await jobs.desk.rows("SELECT * FROM desk.model_usage ORDER BY usage_id")
    assert {row["document_id"] for row in rows} == {f["document_id"] for f in done["filings"]}
    assert all(row["message_id"] for row in rows)  # nothing was left over for a row of its own
    assert {(row["model_source"], row["attempt"]) for row in rows} == {("scripted", 1)}
    assert all(row["usd"] > 0 and row["input_tokens"] > 0 for row in rows)
    assert done["spend"]["replies"] == len(rows)
    assert Decimal(done["spend"]["usd_at_api_prices"]) == sum(row["usd"] for row in rows)
    assert Decimal(done["spend"]["usd_counted"]) == 0  # the free model never reaches a limit


# --- Spending limits --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "named"),
    [
        ("usd_per_filing", "one filing, and the limit is $0.10 (DESK_MAX_USD_PER_FILING)"),
        ("usd_per_job", "this job, and the limit is $0.10 (DESK_MAX_USD_PER_JOB)"),
        ("usd_per_credit_period", "this credit period, and the limit is $0.10"),
    ],
)
async def test_a_job_at_a_limit_waits_and_goes_on_once_it_is_raised(
    jobs: JobDesk, limit: str, named: str
) -> None:
    jobs.counting_every_model(**{limit: Decimal("0.10")})
    job = await jobs.started()
    await jobs.work()
    waiting = await jobs.get(job)
    assert (waiting["state"], waiting["waiting_for"]) == ("waiting_for_person", ["spend_limit"])
    assert named in waiting["problem"]
    assert waiting["attempts"] == 0
    spent = Decimal(waiting["spend"]["usd_counted"])
    assert Decimal("0.10") <= spent < Decimal("0.20")  # the last reply can go a little over

    refused = await jobs.post(f"{job}/resume")
    assert refused.status_code == 409
    assert named in refused.json()["detail"]
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert await jobs.queued() == []

    jobs.counting_every_model()
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    done = await jobs.get(job)
    assert (done["waiting_for"], done["attempts"]) == (["approval"], 1)


async def test_a_job_that_is_over_a_limit_when_it_starts_never_asks_the_model(
    jobs: JobDesk, model: Model
) -> None:
    jobs.counting_every_model()
    job = await jobs.started()
    await _spend_elsewhere(jobs, "scripted")
    asked: list[Request] = []
    model.instead = asked.append
    await jobs.work()
    assert asked == []
    assert (await jobs.get(job))["waiting_for"] == ["spend_limit"]
    assert await jobs.desk.count("desk.model_usage") == 1


async def test_what_claude_has_cost_never_stops_a_free_run(jobs: JobDesk) -> None:
    job = await jobs.started()
    await _spend_elsewhere(jobs, "claude")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert (await jobs.post(f"{job}/resume")).status_code == 202


async def _spend_elsewhere(jobs: JobDesk, source: str) -> None:
    """More than the limit for a credit period, on another loan's job."""
    async with jobs.desk.owner.begin() as conn:
        other = await create_job(conn, ALICE, "other-loan", "its key")
        await record_use(
            conn,
            other.job_id,
            1,
            source,  # ty: ignore[invalid-argument-type]
            ModelUse(
                message_id="m",
                document_id="a1",
                model="x",
                started_at=dt.datetime.now(dt.UTC),
                seconds=1,
                input_tokens=1,
                output_tokens=1,
                cache_write_tokens=0,
                cache_read_tokens=0,
                usd=Decimal(61),
            ),
        )


async def test_claude_code_is_told_how_much_is_left(jobs: JobDesk) -> None:
    """So that it stops by itself, should our own count ever miss something."""
    seen: list[Decimal | None] = []
    real = jobs.agent

    class Agent:
        async def work_on(
            self,
            task: FilingTask,
            checkpoint: Checkpoint,
            log: RunLog,
            *,
            max_usd: Decimal | None = None,
        ) -> str:
            seen.append(max_usd)
            return await real.work_on(task, checkpoint, log, max_usd=max_usd)

    jobs.agent = Agent()
    jobs.counting_every_model(usd_per_filing=Decimal("2.9"), usd_per_job=Decimal(3))
    await jobs.started()
    await jobs.work()
    rows = await jobs.desk.rows(
        "SELECT sum(usd) AS usd FROM desk.model_usage GROUP BY document_id ORDER BY min(usage_id)"
    )
    first, second, _ = [row["usd"] for row in rows]
    assert seen == [Decimal("2.9"), 3 - first, 3 - first - second]


@pytest.mark.parametrize(
    "error",
    [
        ApiError(400, message="Your credit balance is too low to access the Anthropic API."),
        ApiError(400, message="You have reached your specified API usage limits."),
        ApiError(402, "billing_error", "Something new about payment."),
        ApiError(429, "rate_limit_error", "This request would exceed your spend limit."),
    ],
    ids=lambda error: error.message[:20],
)
async def test_an_error_that_may_be_about_money_makes_the_job_wait(
    jobs: JobDesk, model: Model, error: ApiError
) -> None:
    model.instead = lambda _: error
    job = await jobs.started()
    await jobs.work()
    waiting = await jobs.get(job)
    assert (waiting["waiting_for"], waiting["attempts"]) == (["spend_limit"], 0)
    assert "credit-agreement" in waiting["problem"]
    model.instead = lambda _: None
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


async def test_another_error_of_the_model_fails_the_job(jobs: JobDesk, model: Model) -> None:
    model.instead = lambda _: ApiError(400, message="prompt is too long: 9 tokens > 8 maximum")
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert (failed["state"], failed["attempts"]) == ("failed", 1)
    assert "Prompt is too long" in failed["problem"]


# --- Cancelling -------------------------------------------------------------------------


@pytest.mark.skipif(not Path("/proc").exists(), reason="reads Linux's process list")
async def test_cancel_stops_claude_code_within_ten_seconds(
    jobs: JobDesk, model: Model, tmp_path: Path
) -> None:
    """In the worst case: the model never answers, and one filing has only a draft so far."""
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    hangs = asyncio.Event()

    def hang_before_the_second_submit(request: Request) -> None:
        (block,) = model.follow(request)
        if (
            block.get("name") == "mcp__loanbook__submit_change_set"
            and block["input"]["document_id"] == "amendment-1"
        ):
            loop.call_soon_threadsafe(hangs.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()

    model.instead = hang_before_the_second_submit
    try:
        async with jobs.working():
            job = await jobs.started()
            await asyncio.wait_for(hangs.wait(), 30)
            assert await jobs.proposals() == ["pending", "draft"]
            assert _agents(tmp_path)
            await jobs.post(f"{job}/cancel")
            async with asyncio.timeout(10):
                while _agents(tmp_path):  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
            async with asyncio.timeout(5):
                while await jobs.proposals() != ["withdrawn", "withdrawn"]:  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
    finally:
        release.set()
    assert (await jobs.get(job))["state"] == "cancelled"


def _agents(folder: Path) -> list[Path]:
    """The Claude Code processes that work in this folder."""
    found: list[Path] = []
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it ended in the meantime
            if (process / "cwd").readlink() == folder / "agent":
                found.append(process)
    return found
