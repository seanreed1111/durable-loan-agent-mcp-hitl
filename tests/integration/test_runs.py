"""The loan book's part in handing a job over: only its newest run can still write."""

from uuid import uuid4

import pytest

from loan_desk.agent.options import ServerUrls
from loan_desk.agent.scripted import read_script
from loan_desk.loanbook.models import Refused
from loan_desk.mcp_client import McpJobBook, connect, request_headers
from loan_desk.mcp_servers.identity import EPOCH_HEADER, JOB_HEADER
from tests.integration.conftest import Desk
from tests.support import ALICE, BOB, LOAN, TINY_LOAN_SCRIPT
from tests.support.tokens import SignedIn, tokens_of

pytestmark = pytest.mark.integration

AGREEMENT = read_script(TINY_LOAN_SCRIPT).filings[0]


async def test_an_older_run_cant_write_anything(desk: Desk) -> None:
    book, names = desk.loan_book, (ALICE, desk.job_id, LOAN)
    (agreement, *_) = await desk.run_agent()  # with no run number at all, as before phase 5
    await book.start_run(*names, 2)
    filing = (*names, "credit-agreement")
    for epoch in (0, 1):
        for late in (
            book.start_run(*names, epoch),
            book.propose_changes(*filing, AGREEMENT.lines, epoch=epoch),
            book.submit_change_set(*filing, epoch=epoch),
            book.withdraw_change_set(*filing, epoch=epoch),
        ):
            with pytest.raises(Refused) as refused:
                await late
            assert refused.value.code == "superseded"
    assert await book.submit_change_set(*filing, epoch=2) == agreement
    # A number that it wasn't told of yet is fine: this run began, but its word got lost.
    assert await book.submit_change_set(*filing, epoch=3) == agreement


async def test_starting_a_run_can_be_repeated_and_is_in_the_audit_log_once(desk: Desk) -> None:
    for epoch in (1, 1, 4, 4):
        await desk.loan_book.start_run(ALICE, desk.job_id, LOAN, epoch)
    rows = await desk.rows("SELECT * FROM audit.events WHERE tool = 'start_run' ORDER BY event_id")
    assert [row["subject_ids"]["epoch"] for row in rows] == [1, 4]


async def test_nobody_can_lock_another_persons_job(desk: Desk) -> None:
    await desk.loan_book.start_run(BOB, desk.job_id, LOAN, 1_000)
    assert len(await desk.run_agent()) == 3


async def test_an_unknown_loan_has_no_runs(desk: Desk) -> None:
    with pytest.raises(Refused, match="has no nope"):
        await desk.loan_book.start_run(ALICE, uuid4(), "nope", 1)


async def test_the_run_number_goes_over_http_in_a_header(desk: Desk, servers: ServerUrls) -> None:
    await desk.run_agent()
    book = McpJobBook(servers.loan_book, SignedIn(ALICE))
    names = (ALICE, desk.job_id, LOAN)
    await book.start_run(*names, 2)
    with pytest.raises(Refused, match="another worker has taken it over"):
        await book.withdraw_change_set(*names, "amendment-2", epoch=1)
    done = await book.withdraw_change_set(*names, "amendment-2", epoch=2)
    assert done.status == "withdrawn"


@pytest.mark.parametrize("number", ["-1", "two", "1.5", "9" * 12])
async def test_a_run_number_that_isnt_one_is_refused(
    desk: Desk, servers: ServerUrls, number: str
) -> None:
    headers = request_headers(tokens_of(ALICE)["loanbook"], desk.job_id) | {EPOCH_HEADER: number}
    assert JOB_HEADER in headers
    async with connect(servers.loan_book, headers) as client:
        result = await client.call_tool(
            "submit_change_set", {"loan_id": LOAN, "document_id": "credit-agreement"}
        )
    assert result.is_error
    assert f"{EPOCH_HEADER} has to be a number" in str(result.content)
