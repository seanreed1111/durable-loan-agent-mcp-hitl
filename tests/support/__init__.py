"""Shared by the unit and integration tests."""

import datetime as dt
import socket
from pathlib import Path

from loan_desk.loan_file import LoanFile, read_loan_file
from loan_desk.loanbook.models import Actor

ROOT = Path(__file__).parents[2]
TINY_LOAN = ROOT / "loans" / "tiny-loan.toml"
TINY_LOAN_SCRIPT = ROOT / "loans" / "tiny-loan-agent-script.toml"
LOAN = "tiny-loan"

# As they are in tests/support/fake_keycloak.py. Alice and Zoe are analysts, whose jobs the agent
# works on. Dana decides. Bob decides too, in the real Keycloak as well.
ALICE = Actor(subject="id-of-alice", name="Alice", client_id="desk-agent")
ZOE = Actor(subject="id-of-zoe", name="Zoe", client_id="desk-agent")
DANA = Actor(subject="id-of-dana", name="Dana", client_id="desk-web")
BOB = Actor(subject="id-of-bob", name="Bob", client_id="desk-web")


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


def free_port() -> int:
    """The desk's port is part of the address that Keycloak sends people back to. So the desk can't
    just take any free one when it starts, as the servers do."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        return free.getsockname()[1]


def tiny_loan() -> LoanFile:
    return read_loan_file(TINY_LOAN)
