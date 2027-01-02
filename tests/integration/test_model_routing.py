"""Model routing with the real Claude Code, both servers and the real queue. Both models are
scripted. Like the real ones, they know only the text that they were sent."""

import json
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.prompts import SYSTEM_PROMPT
from loan_desk.agent.reading_list import READ_THESE
from loan_desk.agent.router import MODEL, router_of
from loan_desk.agent.runner import SdkAgentRunner
from loan_desk.agent.screening import LOOK_THROUGH, SCREENING_PROMPT, SdkScreener
from loan_desk.agent.scripted import Script, ScriptedModel
from loan_desk.agent.scripted_api import ApiError, Block, Model, Request, ScriptedApi, call, say
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.jobs.filing_loop import Routing
from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.models import ChangeSet
from loan_desk.loanbook.seed import seed_loan
from loan_desk.mcp_client import McpFilings, McpJobBook
from loan_desk.settings import Settings
from tests.integration.agent_support import (
    COMPACT_WINDOW,
    FAKE_KEY,
    FullAfter,
    added_text,
    tool_results,
)
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE
from tests.support.long_loan import QUIET, WORDY, wordy_loan
from tests.support.tokens import sign_ins

pytestmark = pytest.mark.integration

HAIKU = "claude-haiku-5-5"
REPORT = "mcp__screen__report_passages"
ON = Settings.model_validate({"uses_model_routing": True, "screen_min_tokens": 600})


@pytest.fixture
def wordy(tmp_path: Path) -> tuple[LoanFile, Script]:
    return wordy_loan(tmp_path)


@asynccontextmanager
async def jobs_with(
    desk: Desk,
    servers: ServerUrls,
    folder: Path,
    loan: LoanFile,
    model: Model,
    *,
    settings: Settings = ON,
    full_after: FullAfter | None = None,
) -> AsyncGenerator[tuple[JobDesk, ScriptedApi]]:
    await seed_loan(desk.owner, loan)
    await load_filings(desk.owner, WORDY, read_filings(loan))
    with ScriptedApi(model, *([full_after] if full_after else [])) as api:
        async with open_job_desk(desk) as jobs:
            connection = ModelConnection(base_url=api.url, api_key=FAKE_KEY)
            jobs.agent = SdkAgentRunner(
                connection,
                servers,
                sign_ins,
                working_folder=folder / "agent",
                compact_window=COMPACT_WINDOW,
            )
            jobs.book = McpJobBook(servers.loan_book, sign_ins(ALICE))
            jobs.filings = McpFilings(servers.filings, sign_ins(ALICE))
            if settings.uses_model_routing:
                screener = SdkScreener(
                    connection, servers.filings, sign_ins, working_folder=folder / "agent"
                )
                jobs.routing = Routing(router_of(settings), screener, settings.screen_stop_tokens)
            yield jobs, api


def content(change_sets: Sequence[ChangeSet]) -> list[dict[str, Any]]:
    """Without the ids and the times, which are new each time."""
    return [
        change_set.model_dump(
            include={"document_id": True, "status": True, "facilities": True, "lines": True}
        )
        | {
            "lines": [
                line.model_dump(exclude={"change_id", "base_change_id"})
                for line in change_set.lines
            ]
        }
        for change_set in change_sets
        if change_set.status != "withdrawn"
    ]


def asked(api: ScriptedApi, model: str) -> list[Request]:
    return [request for request in api.requests if request["model"] == model]


async def finish(jobs: JobDesk) -> tuple[str, list[dict[str, Any]]]:
    job = await jobs.started(WORDY)
    await jobs.work()
    done = await jobs.get(job)
    assert (done["problem"], done["waiting_for"]) == (None, ["approval"])
    return job, content(await jobs.desk.loan_book.get_change_sets(WORDY))


async def routes(jobs: JobDesk) -> list[tuple[str, str, str]]:
    return [
        (row["document_id"], row["step"], row["model"])
        for row in await jobs.desk.rows("SELECT * FROM desk.model_routes ORDER BY taken_at")
    ]


async def lines_of(jobs: JobDesk, document_id: str) -> list[str]:
    newest = await jobs.latest(document_id, WORDY)
    return [line.term_key for line in newest.lines]


# --- The whole way ----------------------------------------------------------------------


async def test_a_job_ends_the_same_with_and_without_routing(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    loan, script = wordy
    off = Settings(_env_file=None)
    async with jobs_with(desk, servers, tmp_path, loan, ScriptedModel(script), settings=off) as (
        jobs,
        api,
    ):
        job, without = await finish(jobs)
        assert await routes(jobs) == [(f.document_id, "filing", MODEL) for f in loan.filings]
        assert {request["model"] for request in api.requests} == {MODEL}
        assert not any(READ_THESE in "\n".join(added_text(r)) for r in api.requests)
        assert (await jobs.post(f"{job}/cancel")).status_code == 202
        await jobs.work()

    async with jobs_with(desk, servers, tmp_path, loan, ScriptedModel(script)) as (jobs, api):
        _, with_routing = await finish(jobs)
        assert with_routing == without
        assert [len(each["lines"]) for each in with_routing] == [3, 3, 3]
        assert (await routes(jobs))[3:] == [
            ("credit-agreement", "first_look", HAIKU),
            ("credit-agreement", "filing", MODEL),
            ("amendment-1", "first_look", HAIKU),
            ("amendment-1", "filing", MODEL),
            ("amendment-2", "filing", MODEL),  # a short one
        ]
        used = await jobs.desk.rows(
            "SELECT DISTINCT r.step, r.model AS asked, u.model AS answered FROM desk.model_usage u "
            "JOIN desk.model_routes r USING (route_id)"
        )
        assert sorted((r["step"], r["asked"], r["answered"]) for r in used) == [
            ("filing", MODEL, MODEL),
            ("first_look", HAIKU, HAIKU),
        ]
        assert await jobs.desk.count("desk.model_usage WHERE route_id IS NULL") == 0
        kinds = await jobs.desk.rows(
            "SELECT details FROM desk.job_events WHERE kind = 'first_look_done' ORDER BY event_no"
        )
        assert [row["details"]["document_id"] for row in kinds] == [
            "credit-agreement",
            "amendment-1",
        ]


async def test_the_first_look_can_only_read_and_report(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    loan, script = wordy
    async with jobs_with(desk, servers, tmp_path, loan, ScriptedModel(script)) as (jobs, api):
        await finish(jobs)
        looks = asked(api, HAIKU)
        assert {tool["name"] for request in looks for tool in request["tools"]} == {
            "mcp__filings__list_filings",
            "mcp__filings__get_outline",
            "mcp__filings__read_section",
            "mcp__filings__search_filings",
            "mcp__filings__compare_section",
            REPORT,
        }
        for request in looks:
            assert request["output_config"]["effort"] == "low"
            system = "\n".join(block["text"] for block in request["system"])
            assert SCREENING_PROMPT.strip() in system
            assert SYSTEM_PROMPT.strip() not in system
        logged = await jobs.desk.rows("SELECT DISTINCT server, tool FROM audit.events")
        assert ("filings", "flag_sections") in {(r["server"], r["tool"]) for r in logged}


async def test_it_cant_call_a_tool_of_the_loan_book(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    """Not even if a filing has talked it into that."""
    loan, script = wordy
    follow, answers = ScriptedModel(script), []

    def model(request: Request) -> list[Block]:
        if request["model"] != HAIKU:
            return follow(request)
        results = tool_results(request)
        if not results:
            return [
                call(name, loan_id=WORDY, document_id="credit-agreement", has_no_changes=True)
                for name in ("mcp__loanbook__submit_change_set", "mcp__job__finish_filing")
            ]
        answers.append(json.dumps(results))
        return [say("done")]

    async with jobs_with(desk, servers, tmp_path, loan, model) as (jobs, _):
        await finish(jobs)  # the main model reads everything instead
        assert answers
        assert all("No such tool available" in answer for answer in answers)
        assert await lines_of(jobs, "credit-agreement") == [
            "maturity_date",
            "applicable_margin",
            "minimum_liquidity",
        ]


# --- What the first look misses ---------------------------------------------------------


async def test_what_the_program_flags_survives_a_first_look_that_overlooks_everything(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    """And what the program can't flag doesn't: then nobody tells the main model to read it. The
    people who decide see that the section was left out."""
    loan, script = wordy
    sections = {line.source_section for filing in script.filings for line in filing.lines}
    model = ScriptedModel(script, overlooks=sections)
    async with jobs_with(desk, servers, tmp_path, loan, model) as (jobs, _):
        await finish(jobs)
        assert len(await lines_of(jobs, "credit-agreement")) == 3
        assert await lines_of(jobs, "amendment-1") == ["maturity_date", "applicable_margin"]
        proposal = await jobs.latest("amendment-1", WORDY)
        shown = await jobs.get(f"/change-sets/{proposal.change_set_id}")
        assert shown["first_look"]["model"] == HAIKU
        assert QUIET in shown["first_look"]["sections_left_out"]
        page = await jobs.request(
            "GET",
            f"/proposals/{proposal.change_set_id}",
            person="Bob",
            headers={"Host": "desk.localhost"},  # the address of the pages
        )
        assert f"a cheaper model ({HAIKU}) and fixed rules picked the" in page.text
        assert f"201, 202, 203, 204, {QUIET}." in page.text
        short = await jobs.latest("amendment-2", WORDY)
        assert (await jobs.get(f"/change-sets/{short.change_set_id}"))["first_look"] is None


def given(request: Request) -> tuple[str, list[str]]:
    """The filing and the sections of a first look."""
    told = added_text(request)[0]
    sections = told.partition(f"{LOOK_THROUGH}\n")[2].partition("\n\n")[0]
    (document_id,) = re.findall(r"^Filing: (\S+)$", told, re.MULTILINE)
    return document_id, [line.removeprefix("- ") for line in sections.splitlines()]


@pytest.mark.parametrize("trick", ["reports before it can read", "reads another loan"])
async def test_a_section_that_it_only_pretends_to_have_read_isnt_left_out(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script], trick: str
) -> None:
    """A filing can have talked it into either. Then the main model is told to read all of them."""
    loan, script = wordy
    follow = ScriptedModel(script)
    is_at_once = trick == "reports before it can read"
    of = WORDY if is_at_once else "other-loan"

    def model(request: Request) -> list[Block]:
        if request["model"] != HAIKU:
            return follow(request)
        document_id, sections = given(request)
        nothing = call(REPORT, passages=[])
        if not (results := tool_results(request)):
            pages = [
                call(
                    "mcp__filings__read_section",
                    loan_id=of,
                    document_id=document_id,
                    section_id=section_id,
                )
                for section_id in sections
            ]
            return [*pages, nothing] if is_at_once else pages
        return [nothing] if len(results) == len(sections) else [say("done")]

    async with jobs_with(desk, servers, tmp_path, loan, model) as (jobs, _):
        other = loan.loan.model_copy(update={"loan_id": "other-loan"})
        other_loan = loan.model_copy(update={"loan": other})
        await seed_loan(desk.owner, other_loan)
        await load_filings(desk.owner, "other-loan", read_filings(other_loan))
        _, change_sets = await finish(jobs)
        assert [len(each["lines"]) for each in change_sets] == [3, 3, 3]
        rows = await jobs.desk.rows("SELECT outcome, section_ids, unread FROM desk.screenings")
        assert [row["outcome"] for row in rows] == ["reported"] * 2
        assert all(row["unread"] == row["section_ids"] for row in rows)


# --- When it goes wrong -----------------------------------------------------------------


def without(request: Request, calls: set[str]) -> list[dict[str, Any]]:
    """So that the script goes on as if these had never happened."""
    return [
        message
        if isinstance(message["content"], str)
        else message
        | {
            "content": [
                block
                for block in message["content"]
                if not {block.get("id"), block.get("tool_use_id")} & calls
            ]
        }
        for message in request["messages"]
    ]


@pytest.mark.parametrize("tries", [1, 2])
async def test_a_wrong_quote_gets_one_more_try_and_then_the_main_model_reads_everything(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script], tries: int
) -> None:
    loan, script = wordy
    follow = ScriptedModel(script)
    wrong = {"section_id": "1.1", "term_key": "maturity_date", "quote": "It matures never."}

    def model(request: Request) -> list[Block]:
        if request["model"] != HAIKU:
            return follow(request)
        refused = {r["tool_use_id"] for r in tool_results(request) if r.get("is_error")}
        (block,) = follow(request | {"messages": without(request, refused)})
        if block.get("name") == REPORT and len(refused) < tries:
            return [call(REPORT, passages=[wrong])]
        return [block]

    async with jobs_with(desk, servers, tmp_path, loan, model) as (jobs, api):
        await finish(jobs)
        rows = await jobs.desk.rows("SELECT outcome, problem FROM desk.screenings")
        outcomes = {row["outcome"] for row in rows}
        told = ["\n".join(added_text(request)) for request in asked(api, MODEL)]
        assert await lines_of(jobs, "amendment-1") == [
            "maturity_date",
            "applicable_margin",
            "minimum_liquidity",
        ]
        if tries == 1:
            assert outcomes == {"reported"}
            assert any(READ_THESE in text for text in told)
        else:
            assert outcomes == {"failed"}
            assert all("refused twice" in row["problem"] for row in rows)
            assert not any(READ_THESE in text for text in told)
            reasons = await jobs.desk.rows(
                "SELECT reason FROM desk.model_routes WHERE step = 'filing' ORDER BY taken_at"
            )
            assert [row["reason"].startswith("The first look didn't work") for row in reasons] == [
                True,
                True,
                False,
            ]


@pytest.mark.parametrize(
    "error",
    [
        ApiError(404, "not_found_error"),
        ApiError(400, message="this model does not support the effort parameter"),
    ],
    ids=["no such model", "a request that it can't take"],
)
async def test_an_error_of_the_cheaper_model_doesnt_stop_the_job(
    desk: Desk,
    servers: ServerUrls,
    tmp_path: Path,
    wordy: tuple[LoanFile, Script],
    error: ApiError,
) -> None:
    loan, script = wordy
    follow = ScriptedModel(script)

    def model(request: Request) -> list[Block] | ApiError:
        return error if request["model"] == HAIKU else follow(request)

    async with jobs_with(desk, servers, tmp_path, loan, model) as (jobs, _):
        _, change_sets = await finish(jobs)
        assert [len(each["lines"]) for each in change_sets] == [3, 3, 3]
        outcomes = await jobs.desk.rows("SELECT outcome FROM desk.screenings")
        assert [row["outcome"] for row in outcomes] == ["failed"] * 2  # once for each long filing
        steps = await jobs.desk.rows("SELECT attempts FROM desk.job_steps")
        assert {row["attempts"] for row in steps} == {1}  # it cost the filing no try


async def test_a_first_look_that_gets_too_full_is_given_up(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    """Before Claude Code could sum it up, and leave something out."""
    loan, script = wordy
    async with jobs_with(
        desk,
        servers,
        tmp_path,
        loan,
        ScriptedModel(script),
        full_after=FullAfter("mcp__filings__read_section", "credit-agreement", call=3),
    ) as (jobs, _):
        _, change_sets = await finish(jobs)
        assert [len(each["lines"]) for each in change_sets] == [3, 3, 3]
        rows = await jobs.desk.rows(
            "SELECT r.document_id, s.outcome, s.problem FROM desk.screenings s "
            "JOIN desk.model_routes r USING (route_id) ORDER BY r.taken_at"
        )
        assert [(r["document_id"], r["outcome"]) for r in rows] == [
            ("credit-agreement", "failed"),
            ("amendment-1", "reported"),
        ]
        assert "DESK_SCREEN_STOP_TOKENS" in rows[0]["problem"]


# --- After a conversation was shortened, and after a rejection --------------------------


async def test_the_list_is_back_after_the_conversation_was_shortened(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    loan, script = wordy
    full = FullAfter("mcp__loanbook__get_terms", "amendment-1")
    async with jobs_with(desk, servers, tmp_path, loan, ScriptedModel(script), full_after=full) as (
        jobs,
        api,
    ):
        _, change_sets = await finish(jobs)
        assert full.has_been
        assert [len(each["lines"]) for each in change_sets] == [3, 3, 3]
        reminded = [
            text
            for request in asked(api, MODEL)
            for text in added_text(request)
            if "You are working on this filing." in text and "amendment-1" in text
        ]
        assert reminded
        assert all(f"{READ_THESE}\n- " in text for text in reminded)


async def test_what_is_done_again_goes_to_the_main_model_with_more_effort(
    desk: Desk, servers: ServerUrls, tmp_path: Path, wordy: tuple[LoanFile, Script]
) -> None:
    loan, script = wordy
    async with jobs_with(desk, servers, tmp_path, loan, ScriptedModel(script)) as (jobs, api):
        await finish(jobs)
        looks, before = len(asked(api, HAIKU)), len(api.requests)
        first = await jobs.latest("credit-agreement", WORDY)
        assert (await jobs.decide(first, 0)).status_code == 200
        await jobs.work()
        again = (await routes(jobs))[5:]
        assert again[0] == ("credit-agreement", "redo", MODEL)
        assert len(asked(api, HAIKU)) == looks  # nothing is looked at twice
        efforts = [r["output_config"]["effort"] for r in api.requests[before:]]
        assert efforts[0] == "high"
        assert not any(
            READ_THESE in text for r in api.requests[before:] for text in added_text(r)[-1:]
        )
