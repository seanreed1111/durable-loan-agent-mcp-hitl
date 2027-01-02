"""Goes through the filings of a job, oldest first, with a checkpoint after each one.

What is done is decided by the loan book: a filing is done once the job's proposal for it is there,
and no part of it has to be done again. So a run that was cut off anywhere is carried on by asking
the loan book again. If the kill came after the agent had submitted and before the checkpoint, the
filing is done and the agent isn't asked a second time.

A filing that was done is opened again when a person rejects part of it, or when something that it
builds on has changed.

A filing for which the agent has asked a person something waits for the answer, and the agent goes
on with the others. One of those may need what the waiting one will say. So if it can't be done, it
waits for the answer too, and the job doesn't fail over it.
"""

import asyncio
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import structlog

from loan_desk.agent.job_state import (
    MAX_LENGTH,
    SHORTEST_MAX_LENGTH,
    render_answer,
    render_job_state,
    render_redo,
)
from loan_desk.agent.memory import NewNote, Note
from loan_desk.agent.prompts import reminder
from loan_desk.agent.reading_list import short_reading_list
from loan_desk.agent.router import OneModelRouter
from loan_desk.agent.runner import AgentStopped, TryFailed
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.first_look import FirstLooks
from loan_desk.jobs.questions import FacilityChoice, Form, Question
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import ChangeSet, Refused
from loan_desk.ports import (
    AgentRunner,
    CannotAsk,
    Filing,
    FilingFacts,
    FilingTask,
    JobBook,
    JobFilings,
    JobRecord,
    JobRun,
    ModelRouter,
    NotFinished,
    PassedOn,
    Screener,
    Step,
)

MAX_ATTEMPTS = 5
# For a filing after one that waits for an answer. It gets all of its tries back with the answer.
TRIES_BEHIND_A_QUESTION = 2
STOP_AFTER_SECONDS = 20 * 60.0  # for one try at one filing
# Claude Code passes on no more than 10,000 characters after a compaction, and a few words of its
# own are among them.
LONGEST_REMINDER = 9_500
_ROOM_FOR_ITS_BEGINNING = LONGEST_REMINDER - SHORTEST_MAX_LENGTH - 2
# How many characters of each reason for a rejection. The first number with which they all fit.
_REASONS_IN_IT = (2_000, 1_000, 500, 250, 100)
_LONGEST_READING_LIST = 2_500  # of the characters in a reminder
_BEYOND_16_BITS = re.compile("[\U00010000-\U0010ffff]")

logger = structlog.get_logger()


@dataclass(frozen=True)
class _Standing:
    """Where the job stands at one moment."""

    steps: Sequence[Step]
    own: Mapping[str, ChangeSet]  # by filing, the newest that isn't withdrawn. Can be a draft
    settled: Collection[str]  # filings that another job is done with
    everything: Sequence[ChangeSet]  # of every job for this loan
    forms: Sequence[Form]  # the job's open questions, and what people have answered about the loan
    notes: Sequence[Note]  # of the agent, in this job

    @property
    def submitted(self) -> Mapping[str, ChangeSet]:
        """What needs nothing more from the agent."""
        return {
            name: s
            for name, s in self.own.items()
            if s.status != "draft" and not rules.needs_redo(s)
        }


@dataclass(frozen=True)
class GoneThrough:
    """How a run has left the filings."""

    submitted: Sequence[ChangeSet]  # by this job, in filing order
    has_open_question: bool  # so not every filing is done


@dataclass(frozen=True)
class Routing:
    """Which model does what. By default one does everything."""

    router: ModelRouter = field(default_factory=OneModelRouter)
    screener: Screener | None = None  # without one, nothing gets a first look
    screen_stop_tokens: int = 90_000


@dataclass(frozen=True)
class FilingLoop:
    agent: AgentRunner
    book: JobBook
    filings: JobFilings
    record: JobRecord
    max_attempts: int = MAX_ATTEMPTS
    stop_after: float = STOP_AFTER_SECONDS
    skips_checkpoints: bool = False  # for the kill benchmark
    faults: Faults | None = None
    routing: Routing = field(default_factory=Routing)
    # Filings that an earlier run found to change nothing, if this one has to look for itself.
    _in_doubt: set[str] = field(default_factory=set)
    _still_true: dict[UUID, bool] = field(default_factory=dict)  # of each answer, in this run

    async def run(self, run: JobRun) -> GoneThrough:
        """Have every filing of the loan done that isn't settled yet and doesn't wait for a
        person's answer. Safe to repeat."""
        filings = await self.filings.list_filings(run.loan_id)
        if not filings:
            raise AgentStopped(f"There are no filings for {run.loan_id}.")
        now = await self._look(run)
        await self._take_back_what_is_settled(run, now)
        await self.record.plan([f for f in filings if f.document_id not in now.settled])
        if self.skips_checkpoints:
            await self._start_over(run, now)
        by_id = {filing.document_id: filing for filing in filings}
        while True:
            now = await self._look(run)
            step = await self._next_step(run, now)
            if step is None:
                left = [n for n in by_id if n not in now.submitted and n not in now.settled]
                is_waiting = any(s.state == "blocked" and s.document_id in left for s in now.steps)
                if left and not is_waiting:
                    raise AgentStopped(f"Nothing can settle {left[0]}. This is a mistake in desk.")
                submitted = sorted(now.submitted.values(), key=lambda s: s.document_order)
                return GoneThrough(submitted, has_open_question=is_waiting)
            await self._try(run, filings, by_id[step.document_id], step, now)

    async def _look(self, run: JobRun) -> _Standing:
        everything = await self.book.get_change_sets(run.loan_id)
        own = [s for s in everything if is_of(run, s) and s.document_id not in self._in_doubt]
        return _Standing(
            steps=await self.record.steps(),
            own={s.document_id: s for s in rules.latest(own)},
            settled=rules.settled_filings(s for s in everything if not is_of(run, s)),
            everything=everything,
            forms=[
                form
                for form in await self.record.forms()
                if form.state == "open" or await self._holds(form)
            ],
            notes=await self.record.notes(),
        )

    async def _holds(self, form: Form) -> bool:
        """An answer is about passages of filings. If a newer parser reads one differently now, the
        person hasn't seen what it says, so the agent doesn't get that answer any more."""
        if form.form_id not in self._still_true:
            holds = True
            for passage in form.passages:
                holds = holds and await self.filings.has_quote(
                    form.loan_id, passage.document_id, passage.section_id, passage.quote
                )
            if not holds:
                logger.warning("answer_out_of_date", form_id=str(form.form_id))
            self._still_true[form.form_id] = holds
        return self._still_true[form.form_id]

    async def _start_over(self, run: JobRun, now: _Standing) -> None:
        """Begin at the first filing, as if no run before this one had got anywhere. What a person
        has decided stays."""
        for name, change_set in sorted(
            now.own.items(), key=lambda item: item[1].document_order, reverse=True
        ):
            if change_set.status == "no_changes":  # that can't be taken back
                self._in_doubt.add(name)
            elif change_set.status == "draft" or rules.is_undecided(change_set):
                await self._take_back(run, name)
        now = await self._look(run)
        await self.record.start_over(keep=now.own.keys())

    async def _take_back(self, run: JobRun, document_id: str) -> None:
        try:
            await self.book.withdraw_change_set(
                run.actor, run.job_id, run.loan_id, document_id, epoch=run.epoch
            )
        except Refused as refused:
            if refused.code != "not_pending":  # a person has decided on it in the meantime
                raise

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
        is_going_on = is_behind_a_question = False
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
            elif step.state == "blocked":
                is_behind_a_question = True
            elif (
                is_behind_a_question
                and not is_done
                and step.attempts >= min(TRIES_BEHIND_A_QUESTION, self.max_attempts)
            ):
                continue  # until there is an answer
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
        redo = render_redo(run, name, now.everything)
        facts: FilingFacts | None = None
        passed_on: PassedOn | None = None
        # What is to be done again is listed already, line by line.
        if redo is None and self.routing.screener is not None:
            facts, passed_on = await self._first_looks(self.routing.screener).at(run, filing)
            now = await self._look(run)  # that can have taken a while
        max_usd = await self.record.usd_left(name)
        session = await self.record.begin(name, step.attempts + 1)
        route = self.routing.router.route("filing" if redo is None else "redo", facts)
        if route is not None:
            await self.record.take_route(name, route, passed_on)
        steps = [
            s.model_copy(update={"state": "running"}) if s.document_id == name else s
            for s in now.steps
        ]
        checkpoint = _LoanBookCheckpoint(self, run, filings, filing, passed_on)
        task = FilingTask(
            run=run,
            filing=filing,
            session=session,
            job_state=render_job_state(filings, steps, now.own, name, now.forms, now.notes),
            problem=step.problem,
            is_first_try=step.attempts == 0,
            redo=redo,
            route=route,
            passed_on=passed_on,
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
        after = await self._look(run)
        # If it isn't this try's any more, the agent has asked a person, and may have an answer.
        is_asked = any(
            s.document_id == name and s.state in ("blocked", "pending") for s in after.steps
        )
        if name not in after.submitted and not is_asked:
            logger.warning("try_failed", job_id=str(run.job_id), document_id=name, problem=problem)
            await self.record.note_problem(name, problem)

    def _first_looks(self, screener: Screener) -> FirstLooks:
        return FirstLooks(
            screener,
            self.routing.router,
            self.book,
            self.filings,
            self.record,
            stop_tokens=self.routing.screen_stop_tokens,
            stop_after=self.stop_after,
        )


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
        self,
        loop: FilingLoop,
        run: JobRun,
        filings: Sequence[Filing],
        filing: Filing,
        passed_on: PassedOn | None = None,
    ) -> None:
        self._loop = loop
        self._run = run
        self._filings = filings
        self._filing = filing
        self._current = filing.document_id
        self._passed_on = passed_on
        self._has_asked = False

    async def why_not_propose(self, document_id: str) -> str | None:
        if self._has_asked:
            return (
                f"You have asked a person about {self._current}, so it waits for the answer. Say "
                "in one sentence what you asked, and stop."
            )
        steps = await self._loop.record.steps()
        if any(s.document_id == document_id and s.state == "blocked" for s in steps):
            return (
                f"{document_id} waits for a person's answer. You get it again then. Go on with "
                f"{self._current}, and if that needs the answer too, say so and stop."
            )
        return None

    async def job_state(self) -> str:
        now = await self._loop._look(self._run)
        begins = ""
        to_read = (
            None
            if self._passed_on is None or self._current in now.submitted
            else short_reading_list(self._passed_on, _LONGEST_READING_LIST)
        )
        for longest_reason in _REASONS_IN_IT:
            redo = (
                None
                if self._current in now.submitted
                else render_redo(self._run, self._current, now.everything, longest_reason)
            )
            begins = reminder(self._run.loan_id, self._filing, self._what_next(now), redo, to_read)
            if len(begins) <= _ROOM_FOR_ITS_BEGINNING:
                break
        else:
            end = "\n(cut off here. get_change_sets shows all of it)"
            begins = begins[: _ROOM_FOR_ITS_BEGINNING - len(end)] + end
        room = LONGEST_REMINDER - len(begins) - 2
        stands = render_job_state(
            self._filings,
            now.steps,
            now.own,
            self._current,
            now.forms,
            now.notes,
            max_length=min(MAX_LENGTH, room),
        )
        # Claude Code counts a character such as an emoji as two.
        return _BEYOND_16_BITS.sub("\N{REPLACEMENT CHARACTER}", f"{begins}\n\n{stands}")

    def _what_next(self, now: _Standing) -> str:
        is_blocked = any(s.document_id == self._current and s.state == "blocked" for s in now.steps)
        if self._has_asked and not is_blocked:
            return (
                "You have asked a person about it, and by now there is an answer. Stop, and you "
                "get this filing again with that."
            )
        if is_blocked:
            return (
                "You have asked a person about it, so it waits for the answer. Don't propose or "
                "submit anything for it now. Say in one sentence what you asked, and stop."
            )
        if self._current in now.submitted:
            return (
                "Your proposal for it is submitted. Call finish_filing if you haven't yet, say in "
                "one sentence what you did, and stop."
            )
        return "It isn't done yet, so go on with it."

    async def save_note(self, note: NewNote) -> str:
        await self._loop.record.save_note(self._current, note)
        return f"Saved as {note.key}. Go on."

    async def ask_person(self, document_id: str, question: Question) -> str:
        if document_id != self._current:
            raise CannotAsk(f"You are working on {self._current}, not on {document_id}.")
        loop, loan_id = self._loop, self._run.loan_id
        now = await loop._look(self._run)
        if document_id in now.submitted:
            raise CannotAsk(
                f"You have submitted {document_id} already, so a person decides on it now. Call "
                "finish_filing."
            )
        for passage in question.passages:
            if not await loop.filings.has_quote(
                loan_id, passage.document_id, passage.section_id, passage.quote
            ):
                raise CannotAsk(
                    f"Section {passage.section_id} of {passage.document_id} doesn't say: "
                    f"{passage.quote} Copy the words exactly, from the current text of one section."
                )
        facilities: Sequence[FacilityChoice] = ()
        if question.kind == "unclear_facility":
            facilities = await self._facilities(now)
        form = await loop.record.ask(document_id, question, facilities)
        if form.state == "answered" and self._has_asked:
            return f"A person has answered by now. Stop, and you get {document_id} again with that."
        if form.state == "answered":
            return f"A person has answered this before, so go on.\n{render_answer(form)}"
        self._has_asked = True
        return (
            f"A person is asked. {document_id} waits for the answer, and you get it again then. "
            "Don't propose or submit anything for it now. Say in one sentence what you asked, and "
            "stop."
        )

    async def _facilities(self, now: _Standing) -> Sequence[FacilityChoice]:
        """Those that the loan has, and those that this job has proposed to add."""
        known = (await self._loop.book.get_tracked_terms(self._run.loan_id)).facilities
        found = {
            f.facility_id: FacilityChoice(facility_id=f.facility_id, name=f.name) for f in known
        }
        for change_set in sorted(now.own.values(), key=lambda s: s.document_order):
            for new in change_set.facilities:
                found.setdefault(
                    new.facility_id,
                    FacilityChoice(facility_id=new.facility_id, name=new.name, is_proposed=True),
                )
        if not found:
            raise CannotAsk("The loan has no facilities to choose from.")
        return list(found.values())

    async def finish_filing(self, document_id: str) -> str:
        if self._has_asked and document_id == self._current:
            raise NotFinished(
                f"{document_id} waits for a person's answer, so it isn't done. Say in one sentence "
                "what you asked, and stop."
            )
        if document_id == self._current:
            self._loop._in_doubt.discard(document_id)  # this run has gone through it now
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
                "has_no_changes set to true. If only a person can settle something, call "
                "ask_person."
            )
        await self._loop.record.finish(now.submitted[document_id])
        return f"{document_id} is done. Say in one sentence what you did, and stop."
