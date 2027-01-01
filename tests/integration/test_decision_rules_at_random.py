"""Random sequences of everything that an agent and a person can do, on the real loan book.

Whatever happens, no change is lost: each one ends as written, as rejected by a named person, or in
the job's report. And no job gets stuck: as long as something isn't settled, somebody can act.

It began as a simulation that was written for the plan, before there was any code.
"""

import asyncio
import datetime as dt
import random
from collections.abc import Generator, Sequence
from uuid import UUID, uuid4

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.agent.job_state import LEAVE_ALONE, render_redo
from loan_desk.db import open_engine
from loan_desk.filings.redlines import Run
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    MOST_REWORKS,
    ChangeSet,
    Decision,
    LineDecision,
    ProposedLine,
    Refused,
)
from loan_desk.loanbook.seed import seed_loan
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.loanbook.values import AmountWithTestValue, MaturityValue
from loan_desk.ports import Filing, JobRun, Section
from loan_desk.settings import Settings
from tests.support import ALICE, BOB, DANA, FixedClock, tiny_loan

pytestmark = pytest.mark.integration

TERMS = (("initial", "maturity_date"), ("all", "minimum_liquidity"))
LABELS = {
    "Maturity date, Initial Term Loan": "maturity_date",
    "Minimum liquidity, Whole loan": "minimum_liquidity",
}
START = dt.datetime(2030, 1, 4, tzinfo=dt.UTC)  # after every date below
QUOTE = "These words change something."
HOUR = dt.timedelta(hours=1)


class Filings:
    """A few filings, each with one section that any change can be quoted from."""

    def __init__(self, count: int) -> None:
        self.all = [
            Filing(
                document_id=f"filing-{n}",
                document_order=n,
                title=f"Filing {n}",
                dated=dt.date(2024 + n, 1, 1),
            )
            for n in range(count)
        ]

    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        return self.all

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        return [_SECTION]

    async def read_section(self, loan_id: str, document_id: str, section_id: str) -> Section:
        return _SECTION


_SECTION = Section(section_id="1", heading="1", blocks=((Run(text=QUOTE, mark="plain"),),))


class Walk:
    """One loan, and the people and the agent who do things in any order."""

    def __init__(self, engine: AsyncEngine, loan_id: str, choose: random.Random) -> None:
        self.choose = choose
        self.loan_id = loan_id
        self.filings = Filings(choose.randint(1, 4))
        self.clock = FixedClock(START)
        self.book = PostgresLoanBook(engine, self.filings, self.clock)  # ty: ignore
        # What each filing really changes, and whether that waits for conditions.
        self.truth = {
            filing.document_id: {
                term: choose.random() < 0.25 for term in TERMS if choose.random() < 0.6
            }
            for filing in self.filings.all
        }
        self.jobs = [uuid4()]
        self.did: list[str] = []  # shown when the test fails

    async def run(self) -> None:
        for _ in range(300):
            self.sets = list(await self.book.get_change_sets(self.loan_id))
            self.check()
            settled = rules.settled_filings(self.sets)
            if len(settled) == len(self.filings.all):
                break
            actions = [
                *((self.work, f) for f in self.filings.all if self.is_left(f, settled)),
                *((self.decide, s) for s in self.sets if self.can_be_decided(s)),
                *((self.renew, s) for s in self.sets if self.can_be_decided(s, "expired")),
            ]
            assert actions, f"Nobody can do anything. {self.did}"
            if self.choose.random() < 0.06 and len(self.jobs) < 5:
                await self.end_the_job()
            elif self.choose.random() < 0.04:
                self.clock.moment += 80 * HOUR
                self.did.append("80 hours pass")
            else:
                act, about = self.choose.choice(actions)
                await act(about)  # ty: ignore
        else:
            raise AssertionError(f"It never ends. {self.did}")
        self.check_nothing_is_lost()

    def latest(self, document_id: str) -> ChangeSet | None:
        own = [s for s in self.sets if (s.job_id, s.document_id) == (self.jobs[-1], document_id)]
        return next(iter(rules.latest(own)), None)

    def is_left(self, filing: Filing, settled) -> bool:
        latest = self.latest(filing.document_id)
        if latest is not None:
            return latest.status == "draft" or rules.needs_redo(latest)
        return filing.document_id not in settled

    def can_be_decided(self, change_set: ChangeSet, status: str = "pending") -> bool:
        return (
            change_set.status == status
            and change_set.job_id == self.jobs[-1]
            and not change_set.held_up_by
            and not rules.needs_redo(change_set)
        )

    # --- What they do -------------------------------------------------------------------

    async def work(self, filing: Filing) -> None:
        """The agent proposes what this filing changes and what isn't done yet. It doesn't always
        have something better for what was rejected."""
        name, sets = (
            filing.document_id,
            [s for s in self.sets if s.document_id == filing.document_id],
        )
        told = render_redo(JobRun(ALICE, self.jobs[-1], self.loan_id), name, self.sets)
        to_do = (told or "").partition(LEAVE_ALONE)[0]
        lines: list[ProposedLine] = []
        for (facility_id, term_key), is_conditional in self.truth[name].items():
            about = [
                (s, x)
                for s in sets
                for x in s.lines
                if (x.facility_id, x.term_key) == (facility_id, term_key)
            ]
            was_rejected = any(x.status == "rejected" for _, x in about)
            if told is not None and term_key not in to_do:
                continue
            if was_rejected and self.choose.random() < 0.2:
                continue
            value = (
                MaturityValue(date=dt.date(2030, 1, 1) + dt.timedelta(days=len(about)))
                if term_key == "maturity_date"
                else AmountWithTestValue.model_validate(
                    {"amount": str(1000 + len(about)), "test": "each quarter"}
                )
            )
            lines.append(
                ProposedLine(
                    facility_id=facility_id,
                    term_key=term_key,
                    new_value=value,
                    effective_from=None if is_conditional else filing.dated,
                    source_section="1",
                    source_quote=QUOTE,
                    agent_reason="For the test.",
                )
            )
        names = (ALICE, self.jobs[-1], self.loan_id, name)
        sent = 0
        for line in lines:
            try:
                await self.book.propose_changes(*names, [line])
                sent += 1
            except (
                Refused
            ) as refused:  # the approver's date for an earlier one came too late for it
                assert refused.code == "out_of_order", self.did
                self.did.append(f"{name}: {line.term_key} comes too late")
        luck = self.choose.random()
        if luck < 0.1:
            self.did.append(f"the agent is cut off before it submits {sent} for {name}")
            return
        if luck < 0.3:  # somebody decides while the draft is there
            self.sets = list(await self.book.get_change_sets(self.loan_id))
            if ready := [s for s in self.sets if self.can_be_decided(s)]:
                await self.decide(ready[0])
        try:
            await self.book.submit_change_set(*names, has_no_changes=not sent)
        except Refused as refused:  # a run that was cut off has saved some already
            assert refused.code == "has_lines", self.did
            await self.book.submit_change_set(*names)
        self.did.append(f"the agent proposes {sent} for {name}")

    async def decide(self, change_set: ChangeSet) -> None:
        answers: list[LineDecision] = []
        filing = next(f for f in self.filings.all if f.document_id == change_set.document_id)
        for line in change_set.lines:
            luck = self.choose.random()
            reason = CONDITIONS_NOT_MET if line.is_conditional and luck < 0.1 else "No."
            starts = filing.dated + dt.timedelta(days=self.choose.choice([1, 200, 500]))
            answers.append(
                LineDecision(change_id=line.change_id, is_approved=False, reject_reason=reason)
                if luck < 0.35
                else LineDecision(
                    change_id=line.change_id,
                    is_approved=True,
                    effective_from=starts if line.is_conditional else None,
                )
            )
        decision = Decision(
            change_set_id=change_set.change_set_id,
            payload_sha256=change_set.payload_sha256 or "",
            lines=tuple(answers),
        )
        try:
            result = await self.book.decide_change_set(self.choose.choice([BOB, DANA]), decision)
        except Refused as refused:  # a date that is before the current value's
            assert refused.code == "out_of_order", self.did
            return
        self.did.append(f"{change_set.document_id}: {[x.status for x in result.lines]}")

    async def renew(self, change_set: ChangeSet) -> None:
        await self.book.renew_change_set(BOB, change_set.change_set_id)
        self.did.append(f"{change_set.document_id} is renewed")

    async def end_the_job(self) -> None:
        """Another one begins. If this one failed, or was only just cancelled, what it proposed is
        still there, and nobody can decide on it."""
        is_taken_back = self.choose.random() < 0.5
        for change_set in reversed(self.sets) if is_taken_back else ():
            is_open = change_set.status == "draft" or rules.is_undecided(change_set)
            if change_set.job_id == self.jobs[-1] and is_open:
                await self.book.withdraw_change_set(
                    ALICE, self.jobs[-1], self.loan_id, change_set.document_id
                )
        self.jobs.append(uuid4())
        self.did.append(f"the job {'is cancelled' if is_taken_back else 'fails'}")

    # --- What has to be true ------------------------------------------------------------

    def check(self) -> None:
        for change_set in self.sets:
            assert change_set.rework_no <= MOST_REWORKS, self.did
            if change_set.status == "decided":
                assert change_set.decided_by_name in ("Bob", "Dana")
                assert all(x.status in ("applied", "rejected", "stale") for x in change_set.lines)
        written = [
            (s.document_id, x.facility_id, x.term_key)
            for s in self.sets
            for x in s.lines
            if x.status == "applied"
        ]
        assert len(written) == len(set(written)), f"Something is written twice. {self.did}"

    def check_nothing_is_lost(self) -> None:
        written = {
            (s.document_id, x.term_key) for s in self.sets for x in s.lines if x.status == "applied"
        }
        # By the last job, for those before it as well: they all ended too early.
        jobs = [(job_id, ALICE.subject) for job_id in self.jobs]
        reported = {
            (each.document_id, LABELS[each.term]) for each in rules.not_written(self.sets, jobs)
        }
        assert not written & reported, self.did
        for name, terms in self.truth.items():
            for _, term_key in terms:
                change = (name, term_key)
                assert change in written | reported, f"{change} is lost. {self.did}"


@pytest.fixture(scope="module")
def runner() -> Generator[asyncio.Runner]:
    with asyncio.Runner() as runner:
        yield runner


@given(seed=st.integers(0, 2**32))
@hypothesis_settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
def test_no_change_is_lost_and_no_job_gets_stuck(
    settings: Settings, runner: asyncio.Runner, seed: int
) -> None:
    runner.run(_walk(settings, random.Random(seed)))


async def _walk(settings: Settings, choose: random.Random) -> None:
    tiny, loan_id = (
        tiny_loan(),
        f"loan-{UUID(int=choose.getrandbits(128)).hex[:12]}-{uuid4().hex[:8]}",
    )
    loan = tiny.loan.model_copy(update={"loan_id": loan_id})
    async with open_engine(settings, "desk_owner") as owner:
        await seed_loan(owner, tiny.model_copy(update={"loan": loan}))
    async with open_engine(settings, "loanbook_app") as app:
        await Walk(app, loan_id, choose).run()
