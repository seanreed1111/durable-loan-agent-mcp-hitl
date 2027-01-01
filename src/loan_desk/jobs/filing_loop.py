"""Goes through the filings of a job, oldest first, with a checkpoint after each one.

What is done is decided by the loan book: a filing is done once the job's proposal for it is there,
and no part of it has to be done again. So a run that was cut off anywhere is carried on by asking
the loan book again. If the kill came after the agent had submitted and before the checkpoint, the
filing is done and the agent isn't asked a second time.

A filing that was done is opened again when a person rejects part of it, or when something that it
builds on has changed.
"""

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import structlog

from loan_desk.agent.job_state import render_job_state, render_redo
from loan_desk.agent.runner import AgentStopped, TryFailed
from loan_desk.jobs.faults import Faults
from loan_desk.loanbook import rules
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
    everything: Sequence[ChangeSet]  # of every job for this loan

    @property
    def submitted(self) -> Mapping[str, ChangeSet]:
        """What needs nothing more from the agent."""
        return {
            name: s
            for name, s in self.own.items()
            if s.status != "draft" and not rules.needs_redo(s)
        }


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
        now = await self._look(run)
        await self._take_back_what_is_settled(run, now)
        await self.record.plan([f for f in filings if f.document_id not in now.settled])
        by_id = {filing.document_id: filing for filing in filings}
        while True:
            now = await self._look(run)
            step = await self._next_step(run, now)
            if step is None:
                if left := [n for n in by_id if n not in now.submitted and n not in now.settled]:
                    raise AgentStopped(f"Nothing can settle {left[0]}. This is a mistake in desk.")
                return sorted(now.submitted.values(), key=lambda s: s.document_order)
            await self._try(run, filings, by_id[step.document_id], step, now)

    async def _look(self, run: JobRun) -> _Standing:
        everything = await self.book.get_change_sets(run.loan_id)
        own = [s for s in everything if is_of(run, s)]
        return _Standing(
            steps=await self.record.steps(),
            own={s.document_id: s for s in rules.latest(own)},
            settled=rules.settled_filings(s for s in everything if not is_of(run, s)),
            everything=everything,
        )

    async def _take_back_what_is_settled(self, run: JobRun, now: _Standing) -> None:
        """Another job can have settled a filing while this one had failed. Nobody can decide on
        this one's proposal for it any more."""
        for name, change_set in sorted(
            now.own.items(), key=lambda item: item[1].document_order, reverse=True
        ):
            is_open = change_set.status == "draft" or rules.is_undecided(change_set)
            if is_open and name in now.settled:
                await self.book.withdraw_change_set(
                    run.actor, run.job_id, run.loan_id, name, epoch=run.epoch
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
                if is_done and name in now.own:
                    await self.record.reopen(name, _why_again(now.own[name]))
                    step = step.model_copy(update={"state": "pending", "attempts": 0})
                elif is_done:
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
            redo=render_redo(run, name, now.everything),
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


def is_of(run: JobRun, change_set: ChangeSet) -> bool:
    """Anybody can use a job's id for a proposal, so the person counts too."""
    return (change_set.job_id, change_set.proposed_by) == (run.job_id, run.actor.subject)


def _why_again(change_set: ChangeSet) -> str:
    if change_set.status == "decided":
        return "a person has rejected part of it"
    if rules.is_undecided(change_set):
        return "part of it builds on something that has changed"
    return "its new proposal was begun and not submitted"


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
        if document_id in now.own and rules.needs_redo(now.own[document_id]):
            raise NotFinished(
                f"Part of what was proposed for {document_id} has to be done again. Propose those "
                "lines, corrected, and call submit_change_set. If you have nothing better, call "
                "submit_change_set with has_no_changes set to true."
            )
        if document_id not in now.submitted:
            raise NotFinished(
                f"Nothing is submitted for {document_id} yet. Propose what it changes and call "
                "submit_change_set. If it changes no tracked term, call submit_change_set with "
                "has_no_changes set to true."
            )
        await self._loop.record.finish(now.submitted[document_id])
        return f"{document_id} is done. Say in one sentence what you did, and stop."
