"""Shared by the unit and integration tests."""

import datetime as dt
from pathlib import Path

from loan_desk.loan_file import LoanFile, read_loan_file
from loan_desk.loanbook.models import Actor

ROOT = Path(__file__).parents[1]
TINY_LOAN = ROOT / "loans" / "tiny-loan.toml"
TINY_LOAN_SCRIPT = ROOT / "loans" / "tiny-loan-agent-script.toml"
LOAN = "tiny-loan"

ALICE = Actor(subject="typed:alice", name="Alice", client_id="test-agent")
DANA = Actor(subject="typed:dana", name="Dana", client_id="test-pages")
BOB = Actor(subject="typed:bob", name="Bob", client_id="test-pages")


class AnythingGoes:
    """A Checkpoint for tests that have no job."""

    async def job_state(self) -> str:
        return "Where the job stands: this is a test."

    async def finish_filing(self, document_id: str) -> str:
        return f"{document_id} is done."


class FixedClock:
    def __init__(self, moment: dt.datetime) -> None:
        self.moment = moment

    def now(self) -> dt.datetime:
        return self.moment


def tiny_loan() -> LoanFile:
    return read_loan_file(TINY_LOAN)
