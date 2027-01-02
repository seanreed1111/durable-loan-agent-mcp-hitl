"""Has a cheaper model take the first look at a long filing, and puts together what the main model
is told to read.

The program doesn't rely on that model. What the main model has to read is everything that one of
these points to: the program's own flags, the passages of the first look, and the sections that the
first look never opened. If a quote isn't in the filing, the model gets one more try. After that, or
if the first look fails in any other way, the main model reads the whole filing, as it would without
a first look.

A filing that doesn't fit in one session is split beforehand, and each part is saved when it is
done. So a worker that is killed costs one part at most.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from math import ceil
from typing import NoReturn

import structlog

from loan_desk.agent.runner import OutOfCredit, TryFailed
from loan_desk.mcp_servers.screen import LONGEST_QUOTE, NEW_FACILITY
from loan_desk.ports import (
    Filing,
    FilingFacts,
    FilingFlags,
    FirstLook,
    FirstLookTask,
    FlaggedSection,
    FoundPassage,
    JobBook,
    JobFilings,
    JobRecord,
    JobRun,
    ModelRouter,
    PassagesRefused,
    PassedOn,
    PassedSection,
    Route,
    Screener,
    SignInNeeded,
)

CHARACTERS_PER_TOKEN = 4  # about, for English
TRIES_AT_A_REPORT = 2
# After so many that never came to an end, something about this filing brings the worker down.
MOST_CUT_OFF = 3
# Of what a session may take in, how much is filing text. The rest is for the instructions, the
# tools, what the model says itself, and text that takes more tokens than the estimate.
_PART_FOR_TEXT = 0.5
_LONGEST_NAME = 80  # of what the model made up, in the answer that it gets
_LONGEST_PROBLEM = 500

logger = structlog.get_logger()


def estimate_tokens(characters: int) -> int:
    return ceil(characters / CHARACTERS_PER_TOKEN)


@dataclass(frozen=True)
class FirstLooks:
    """For one job."""

    screener: Screener
    router: ModelRouter
    book: JobBook
    filings: JobFilings
    record: JobRecord
    stop_tokens: int
    stop_after: float

    async def at(self, run: JobRun, filing: Filing) -> tuple[FilingFacts, PassedOn | None]:
        """What is known of a filing before the main model gets it. The second part is None if the
        main model has to read all of it. Safe to repeat: nothing is looked at twice."""
        name = filing.document_id
        terms = (await self.book.get_tracked_terms(run.loan_id)).terms
        flags = await self.filings.flag_sections(run.loan_id, name, terms)
        facts = FilingFacts(
            tokens=estimate_tokens(flags.length),
            is_all_flagged=all(section.flags for section in flags.sections),
        )
        route = self.router.route("first_look", facts)
        if route is None:
            return facts, None
        looks = [
            look
            for look in await self.record.first_looks(name)
            # A newer parser can have read it differently, or there is one more term to look for.
            if look.fingerprint == flags.fingerprint
        ]
        term_keys = {term.term_key for term in terms} | {NEW_FACILITY}
        while True:
            if any(look.outcome == "failed" for look in looks):
                return replace(facts, first_look="failed"), None
            if sum(look.outcome == "begun" for look in looks) >= MOST_CUT_OFF:
                logger.warning("first_look_given_up", job_id=str(run.job_id), document_id=name)
                return replace(facts, first_look="failed"), None
            done = {i for look in looks if look.outcome == "reported" for i in look.section_ids}
            left = [section for section in flags.sections if section.section_id not in done]
            if not left:
                return replace(facts, first_look="done"), put_together(flags, looks)
            task = FirstLookTask(
                run=run,
                filing=filing,
                route=route,
                sections=_first_part(left, int(self.stop_tokens * _PART_FOR_TEXT)),
                terms=terms,
                stop_tokens=self.stop_tokens,
            )
            looks.append(await self._look(task, flags, term_keys, route))

    async def _look(
        self, task: FirstLookTask, flags: FilingFlags, term_keys: set[str], route: Route
    ) -> FirstLook:
        name, sections = task.filing.document_id, task.sections
        ids = tuple(section.section_id for section in sections)
        max_usd = await self.record.usd_left(name)
        look_id = await self.record.begin_first_look(name, route, flags.fingerprint, ids)
        desk = _Desk(self.filings, task, term_keys)
        look = FirstLook(look_id=look_id, fingerprint=flags.fingerprint, section_ids=ids)
        problem: str | None = None
        try:
            async with asyncio.timeout(self.stop_after):
                await self.screener.look(task, desk, self.record, max_usd=max_usd)
        except TimeoutError:
            problem = f"It wasn't done after {self.stop_after / 60:.0f} minutes."
        except TryFailed as failed:
            problem = str(failed)
        except (OutOfCredit, SignInNeeded) as stopped:
            problem = str(stopped)
            if not (isinstance(stopped, OutOfCredit) and stopped.may_be_something_else):
                await self._end(name, look, outcome="stopped", problem=problem)
                raise
            # If it was money after all, the main model hears of it next.
        if desk.problem is not None:
            problem = desk.problem
        elif not desk.has_report and problem is None:
            problem = "It stopped without a report."
        if problem is not None:
            logger.warning(
                "first_look_failed", job_id=str(task.run.job_id), document_id=name, problem=problem
            )
            return await self._end(name, look, outcome="failed", problem=problem)
        return await self._end(
            name,
            look,
            outcome="reported",
            passages=tuple(desk.passages),
            unread=tuple(i for i in ids if not desk.has_seen(i)),
        )

    async def _end(self, document_id: str, look: FirstLook, **how: object) -> FirstLook:
        if isinstance(problem := how.get("problem"), str):
            how["problem"] = problem[:_LONGEST_PROBLEM]
        ended = look.model_copy(update=how)
        await self.record.end_first_look(document_id, ended)
        return ended


def _first_part(sections: Sequence[FlaggedSection], most_tokens: int) -> Sequence[FlaggedSection]:
    """As many as fit in one session, and at least one."""
    part: list[FlaggedSection] = []
    tokens = 0
    for section in sections:
        tokens += estimate_tokens(section.length)
        if part and tokens > most_tokens:
            break
        part.append(section)
    return part


def put_together(flags: FilingFlags, looks: Sequence[FirstLook]) -> PassedOn:
    """Everything that anybody has pointed to, in the order of the filing."""
    reported = [look for look in looks if look.outcome == "reported"]
    found: dict[str, list[str]] = {}
    for look in reported:
        for passage in look.passages:
            terms = found.setdefault(passage.section_id, [])
            if passage.term_key not in terms:
                terms.append(passage.term_key)
    unread = {section_id for look in reported for section_id in look.unread}
    seen = {section_id for look in reported for section_id in look.section_ids} - unread
    passed: list[PassedSection] = []
    left_out: list[str] = []
    for section in flags.sections:
        section_id = section.section_id
        if section.flags or section_id in found or section_id not in seen:
            passed.append(
                PassedSection(
                    section_id=section_id,
                    flags=section.flags,
                    term_keys=section.term_keys,
                    found_for=tuple(found.get(section_id, ())),
                    is_unread=section_id not in seen,
                )
            )
        else:
            left_out.append(section_id)
    return PassedOn(
        compared_with=flags.compared_with,
        sections=tuple(passed),
        left_out=tuple(left_out),
        gone=flags.gone,
    )


@dataclass
class _Desk:
    """A FirstLookDesk. It believes the filing and not the model."""

    filings: JobFilings
    task: FirstLookTask
    term_keys: set[str]
    passages: Sequence[FoundPassage] = ()
    has_report: bool = False
    problem: str | None = None  # why there is nothing more to hope for
    _refusals: int = 0
    _pages: dict[tuple[str, str], tuple[set[int], int]] = field(default_factory=dict)

    def has_read(self, section_id: str, view: str, page: int, pages: int) -> None:
        seen, _ = self._pages.get((section_id, view), (set(), 0))
        self._pages[section_id, view] = (seen | {page}, pages)

    def has_seen(self, section_id: str) -> bool:
        """All of its pages, as the filing reads now."""
        seen, pages = self._pages.get((section_id, "current"), (set(), 1))
        return seen >= set(range(1, pages + 1))

    async def report(self, passages: Sequence[FoundPassage]) -> str:
        if self.problem is not None:
            raise PassagesRefused(f"{self.problem} Stop here.")
        own = {section.section_id for section in self.task.sections}
        for passage in passages:
            section_id, term_key = passage.section_id[:_LONGEST_NAME], passage.term_key
            if passage.section_id not in own:
                await self.refuse(
                    f"{section_id} isn't one of your sections.", "it names a section of nobody"
                )
            if term_key not in self.term_keys:
                await self.refuse(
                    f"{term_key[:_LONGEST_NAME]} isn't one of the tracked terms.",
                    "it names a term of nobody",
                )
            if len(passage.quote) > LONGEST_QUOTE or not await self.filings.has_quote(
                self.task.run.loan_id,
                self.task.filing.document_id,
                passage.section_id,
                passage.quote,
            ):
                await self.refuse(
                    f"Section {section_id} doesn't say: {passage.quote[:LONGEST_QUOTE]} Copy the "
                    "words exactly, from the current text of that section, and no more than "
                    f"{LONGEST_QUOTE} characters.",
                    "it quotes words that the section doesn't say",
                )
        # A second report adds to the first. Nothing that was found once can be taken back.
        self.passages = tuple(dict.fromkeys((*self.passages, *passages)))
        self.has_report = True
        return 'Thank you. Say "done" and stop.'

    async def refuse(self, problem: str, kind: str) -> NoReturn:
        self._refusals += 1
        if self._refusals >= TRIES_AT_A_REPORT:
            self.problem = f"Its report was refused twice. The last time, {kind}."
            raise PassagesRefused(f"{problem} That was the last try. Stop here.")
        raise PassagesRefused(f"{problem} Correct it, and hand in all of it once more.")
