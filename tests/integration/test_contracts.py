"""The Postgres stores and the scripted agent keep the promises in ports.py."""

import pytest

from tests.contracts import check_agent_runner, check_filing_store, check_loan_book
from tests.integration.conftest import Desk
from tests.support import ALICE, DANA, LOAN

pytestmark = pytest.mark.integration


async def test_postgres_loan_book(desk: Desk) -> None:
    await check_loan_book(desk.loan_book, desk.agent, desk.filings, ALICE, DANA)


async def test_postgres_filing_store(desk: Desk) -> None:
    await check_filing_store(desk.filings, LOAN)


async def test_scripted_agent(desk: Desk) -> None:
    await check_agent_runner(desk.agent, desk.loan_book, desk.filings, ALICE)
