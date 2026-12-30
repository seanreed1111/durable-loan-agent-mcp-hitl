"""Goes through the filings of a job, oldest first, with a checkpoint after each one.

What is done is decided by the loan book: a filing is done once the job's proposal for it is there.
So a run that was cut off anywhere is carried on by asking the loan book again. If the kill came
after the agent had submitted and before the checkpoint, the filing is done and the agent isn't
asked a second time.
"""

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

import structlog

from loan_desk.agent.job_state import render_job_state
from loan_desk.agent.runner import AgentStopped, TryFailed
from loan_desk.jobs.faults import Faults
from loan_desk.loanbook.models import ChangeSet
from loan_desk.ports import (
    AgentRunner,
    Filing,
    FilingList,
    FilingTask,
    JobBook,
    JobRecord,
    JobRun,
    NotFinished,
    Step,
)

MAX_ATTEMPTS = 5
STOP_AFTER_SECONDS = 20 * 60.0  # for one try at one filing

logger = structlog.get_logger()


@dataclass(frozen=True)
class _Standing:
    """Where the job stands at one moment."""

    steps: Sequence[Step]
    own: Mapping[str, ChangeSet]  # by filing, the newest that isn't withdrawn. Can be a draft
    settled: Collection[str]  # filings that another job is done with

    @property
    def submitted(self) -> Mapping[str, ChangeSet]:
        return {name: s for name, s in self.own.items() if s.status != "draft"}


@dataclass(frozen=True)
class FilingLoop:
    agent: AgentRunner
    book: JobBook
    filings: FilingList
    record: JobRecord
    max_attempts: int = MAX_ATTEMPTS
    stop_after: float = STOP_AFTER_SECONDS
    faults: Faults | None = None

    async def run(self, run: JobRun) -> Sequence[ChangeSet]:
        """Have every filing of the loan done that isn't settled yet. Gives what the job has
        submitted, in filing order. Safe to repeat."""
        filings = await self.filings.list_filings(run.loan_id)
        if not filings:
            raise AgentStopped(f"There are no filings for {run.loan_id}.")
        settled = (await self._look(run)).settled
        await self.record.plan([f for f in filings if f.document_id not in settled])
        by_id = {filing.document_id: filing for filing in filings}
        while True:
            now = await self._look(run)
            step = await self._next_step(run, now)
            if step is None:
                return sorted(now.submitted.values(), key=lambda s: s.document_order)
            await self._try(run, filings, by_id[step.document_id], step, now)

    async def _look(self, run: JobRun) -> _Standing:
        own: dict[str, ChangeSet] = {}
        others: dict[tuple[UUID, str], ChangeSet] = {}
        everything = await self.book.get_change_sets(run.loan_id)
        for change_set in sorted(everything, key=lambda s: s.revision):  # the newest one stays
            if change_set.status == "withdrawn":
                continue
            if change_set.job_id != run.job_id:
                others[change_set.job_id, change_set.document_id] = change_set
            elif change_set.proposed_by == run.actor.subject:
                own[change_set.document_id] = change_set
        return _Standing(
            steps=await self.record.steps(),
            own=own,
            settled={s.document_id for s in others.values() if is_settled(s)},
        )

    async def _next_step(self, run: JobRun, now: _Standing) -> Step | None:
        """The first filing that is left. Puts right what the steps don't know yet."""
        is_going_on = False
        for step in now.steps:
            name, is_done = step.document_id, step.state == "done"
            if name in now.submitted:
                # Cut off between the two, or the agent has replaced its proposal since.
                if not is_done or step.change_set_id != now.submitted[name].change_set_id:
                    await self.record.finish(now.submitted[name])
                is_going_on = True
            elif name in now.settled:
                if not is_done:
                    await self.record.drop(name)
            else:
                if is_done:
                    problem = "Its proposal was withdrawn after that."
                    await self.record.note_problem(name, problem)
                    step = step.model_copy(update={"state": "pending", "problem": problem})
                if is_going_on and self.faults:
                    await self.faults.reach("between_filings", run, name)
                return step
        return None

    async def _try(
        self, run: JobRun, filings: Sequence[Filing], filing: Filing, step: Step, now: _Standing
    ) -> None:
        """One try at one filing. Whether it worked shows when the loan book is asked again."""
        name = filing.document_id
        if step.attempts >= self.max_attempts:
            raise AgentStopped(
                f"The agent didn't finish {name} in {self.max_attempts} tries. "
                f"The last one: {step.problem or 'its worker was stopped.'}"
            )
        max_usd = await self.record.usd_left(name)
        session = await self.record.begin(name, step.attempts + 1)
        steps = [
            s.model_copy(update={"state": "running"}) if s.document_id == name else s
            for s in now.steps
        ]
        checkpoint = _LoanBookCheckpoint(self, run, filings, name)
        task = FilingTask(
            run=run,
            filing=filing,
            session=session,
            job_state=render_job_state(filings, steps, now.own, name),
            problem=step.problem,
            is_first_try=step.attempts == 0,
        )
        try:
            async with asyncio.timeout(self.stop_after):
                said = await self.agent.work_on(task, checkpoint, self.record, max_usd=max_usd)
            problem = f"It stopped with nothing submitted. It said: {said or 'nothing'}"
        except TimeoutError:
            problem = f"It wasn't done after {self.stop_after / 60:.0f} minutes."
        except TryFailed as failed:
            # What went wrong may be in the conversation, such as one that is too long.
            problem = str(failed)
            await self.record.forget_session()
        if name not in (await self._look(run)).submitted:
            logger.warning("try_failed", job_id=str(run.job_id), document_id=name, problem=problem)
            await self.record.note_problem(name, problem)


def is_settled(change_set: ChangeSet) -> bool:
    """Is a filing done with? If a person rejected all of it, the next job may try again."""
    return change_set.status == "no_changes" or (
        change_set.status == "decided" and any(x.status == "applied" for x in change_set.lines)
    )


class _LoanBookCheckpoint:
    """A Checkpoint for one filing. It believes the loan book and not the agent."""

    def __init__(
        self, loop: FilingLoop, run: JobRun, filings: Sequence[Filing], current: str
    ) -> None:
        self._loop = loop
        self._run = run
        self._filings = filings
        self._current = current

    async def job_state(self) -> str:
        now = await self._loop._look(self._run)
        return render_job_state(self._filings, now.steps, now.own, self._current)

    async def finish_filing(self, document_id: str) -> str:
        now = await self._loop._look(self._run)
        if document_id != self._current:
            if any(s.document_id == document_id and s.state == "done" for s in now.steps):
                return f"{document_id} was done already. Go on with {self._current}."
            raise NotFinished(f"You are working on {self._current}, not on {document_id}.")
        if document_id not in now.submitted:
            raise NotFinished(
                f"Nothing is submitted for {document_id} yet. Propose what it changes and call "
                "submit_change_set. If it changes no tracked term, call submit_change_set with "
                "has_no_changes set to true."
            )
        await self._loop.record.finish(now.submitted[document_id])
        return f"{document_id} is done. Say in one sentence what you did, and stop."
