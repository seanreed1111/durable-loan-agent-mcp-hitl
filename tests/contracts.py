"""What every implementation of a Protocol in ``loan_desk.ports`` has to do.

A new implementation calls the same check from its own test.
"""

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from mcp.client.oauth import AuthContext, OAuthStore, StoreKey
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.agent.memory import LONGEST_NOTE, MOST_NOTES, CannotNote, NewNote
from loan_desk.audit.log import Event
from loan_desk.auth.scopes import RESOURCES
from loan_desk.jobs.questions import Question
from loan_desk.jobs.steps import MemoryJobRecord
from loan_desk.loanbook.models import Actor, ChangeSet, Decision, LineDecision, Refused
from loan_desk.ports import (
    AgentRunner,
    ApprovalBook,
    AuditLog,
    Clock,
    Filing,
    FilingStore,
    FilingTask,
    FirstLook,
    FoundPassage,
    JobBook,
    JobFilings,
    JobQueue,
    JobRecord,
    JobRun,
    LoanBook,
    PassedOn,
    Route,
    TokenSource,
)
from tests.direct_agent import go_through
from tests.support import tiny_loan


def check_clock(clock: Clock) -> None:
    now = clock.now()
    assert now.utcoffset() == dt.timedelta(0)
    assert clock.now() >= now


async def check_audit_log(
    log: AuditLog, rows: Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
) -> None:
    """``rows`` reads the log, oldest first. ``log`` is the loan book server's."""
    before = len(await rows())
    actor = Actor(subject="id-of-alice", name="Alice", client_id="desk-agent")
    event = Event(
        server="loanbook",
        tool="get_terms",
        outcome="ok",
        arguments_sha256="0" * 64,
        ids={"loan_id": "x"},
        actor=actor,
        job_id=uuid4(),
        tool_use_id="toolu_1",
    )
    await log.append(event)
    await log.append(replace(event, outcome="denied"))  # never mistaken for a repeat
    first, second = (await rows())[before:]
    assert (first["outcome"], second["outcome"]) == ("ok", "denied")
    assert (first["actor_sub"], first["job_id"]) == (actor.subject, event.job_id)
    assert (first["subject_ids"], first["tool_use_id"]) == ({"loan_id": "x"}, "toolu_1")
    assert first["at"] <= second["at"]


async def check_filing_store(store: FilingStore, loan_id: str) -> None:
    filings = await store.list_filings(loan_id)
    assert filings
    orders = [filing.document_order for filing in filings]
    assert orders == sorted(set(orders))
    assert len({filing.document_id for filing in filings}) == len(filings)
    for filing in filings:
        sections = await store.list_sections(loan_id, filing.document_id)
        assert sections
        assert all(section.text for section in sections)
        assert len({section.section_id for section in sections}) == len(sections)
        outline = await store.get_outline(loan_id, filing.document_id)
        assert [(s.section_id, s.heading) for s in outline] == [
            (s.section_id, s.heading) for s in sections
        ]
        assert all(summary.length > 0 for summary in outline)
        for section in sections:
            assert section == await store.read_section(
                loan_id, filing.document_id, section.section_id
            )
            heading = section.text.splitlines()[0]
            where = (loan_id, filing.document_id, section.section_id)
            assert await store.has_quote(*where, heading)
            assert not await store.has_quote(*where, f"{heading} and no xylophone")
            assert not await store.has_quote("no-such-loan", *where[1:], heading)
            hits = await store.search(loan_id, f'"{heading}"', document_id=filing.document_id)
            assert section.section_id in {hit.section_id for hit in hits}
        flags = await store.flag_sections(loan_id, filing.document_id, tiny_loan().terms)
        assert [s.section_id for s in flags.sections] == [s.section_id for s in sections]
        assert flags == await store.flag_sections(loan_id, filing.document_id, tiny_loan().terms)
        assert any(section.flags for section in flags.sections)
    unknown = await store.flag_sections(loan_id, "no-such-filing", tiny_loan().terms)
    assert unknown.sections == ()
    assert await store.list_filings("no-such-loan") == []
    assert await store.list_sections(loan_id, "no-such-filing") == []
    assert await store.list_sections("no-such-loan", filings[0].document_id) == []
    assert await store.get_outline(loan_id, "no-such-filing") == []
    assert await store.read_section(loan_id, filings[0].document_id, "no-such-section") is None
    assert await store.search(loan_id, "xylophone") == []
    assert await store.search("no-such-loan", "maturity") == []
    assert len(await store.search(loan_id, "maturity or agreement", limit=2)) == 2


async def check_agent_runner(
    agent: AgentRunner, book: JobBook, store: FilingStore, actor: Actor
) -> None:
    """It submits one set for the filing that it is given, and marks the filing as done. Working on
    the same filing again changes nothing."""
    loan_id, job_id = "tiny-loan", uuid4()
    filings = await store.list_filings(loan_id)
    run, record = JobRun(actor, job_id, loan_id), MemoryJobRecord()
    await record.plan(filings)
    finished: list[str] = []

    class Noting:
        async def why_not_propose(self, document_id: str) -> str | None:
            return None

        async def job_state(self) -> str:
            return "Nothing is done yet."

        async def ask_person(self, document_id: str, question: Question) -> str:
            raise AssertionError("There is nothing to ask about this loan.")

        async def save_note(self, note: NewNote) -> str:
            raise AssertionError("This agent takes no notes of these filings.")

        async def finish_filing(self, document_id: str) -> str:
            finished.append(document_id)
            return "done"

    for filing in (*filings, *filings):
        before = await book.get_change_sets(loan_id)
        name = filing.document_id
        task = FilingTask(run, filing, await record.begin(name, 1), "Nothing is done yet.")
        await agent.work_on(task, Noting(), record)
        after = await book.get_change_sets(loan_id)
        if finished.count(name) == 1:
            (new,) = [s for s in after if s not in before]
            assert (new.document_id, new.job_id, new.proposed_by) == (name, job_id, actor.subject)
            assert new.status in ("pending", "no_changes")
        else:
            assert after == before
    assert finished == [filing.document_id for filing in (*filings, *filings)]


async def check_job_record(record: JobRecord, filings: Sequence[Filing]) -> None:
    """A step for each filing, in order, that remembers how it went."""
    first, second, *_ = [filing.document_id for filing in filings]

    async def states() -> list[tuple[str, str, int]]:
        return [(s.document_id, s.state, s.attempts) for s in await record.steps()]

    await record.plan(filings)
    assert await states() == [(f.document_id, "pending", 0) for f in filings]
    session = await record.begin(first, 1)
    assert not session.is_resumed
    assert (await states())[0] == (first, "running", 1)
    await record.note_problem(first, "It lost its way.")
    await record.plan(filings)  # changes nothing
    assert (await record.steps())[0].problem == "It lost its way."
    assert (await states())[0] == (first, "pending", 1)
    await record.forget_session()
    again = await record.begin(first, 2)
    assert again.session_id != session.session_id

    done = ChangeSet(
        change_set_id=uuid4(),
        loan_id="tiny-loan",
        document_id=first,
        document_order=1,
        job_id=uuid4(),
        revision=1,
        proposed_by="x",
        proposed_by_name="x",
        status="no_changes",
        payload_sha256=None,
        facilities=(),
        lines=(),
    )
    for _ in range(2):
        await record.finish(done)
        step = (await record.steps())[0]
        assert (step.state, step.problem, step.changes) == ("done", None, 0)
    await check_notes(record, first, second)
    await check_first_looks(record, first, second)
    await record.drop(second)
    assert second not in [step.document_id for step in await record.steps()]
    await record.note_problem(first, "It was withdrawn.")
    assert (await states())[0] == (first, "pending", 2)
    await record.finish(done)
    await record.reopen(first, "A person rejected part of it.")
    assert (await states())[0] == (first, "pending", 0)  # with all of its tries
    await record.begin(first, 1)
    await record.finish(done)
    await record.start_over(keep=[first])
    assert (await states())[0] == (first, "done", 1)
    await record.start_over(keep=[])
    step = (await record.steps())[0]
    assert (step.state, step.attempts, step.change_set_id, step.changes) == (
        "pending",
        1,
        None,
        None,
    )
    assert await record.usd_left(first) is None  # nothing here costs money


async def check_first_looks(record: JobRecord, first: str, second: str) -> None:
    """What came of one stays for the next run. One that was cut off stays too."""
    route = Route(step="first_look", model="claude-haiku-5-5", effort="low", reason="It is long.")
    assert await record.first_looks(first) == []
    begun = await record.begin_first_look(first, route, "abc", ["1", "2"])
    look = FirstLook(look_id=begun, fingerprint="abc", section_ids=("1", "2"))
    assert await record.first_looks(first) == [look]
    done = look.model_copy(
        update={
            "outcome": "reported",
            "passages": (FoundPassage(section_id="1", term_key="t", quote='"<x>" means 1.'),),
            "unread": ("2",),
        }
    )
    await record.end_first_look(first, done)
    failed = look.model_copy(update={"outcome": "failed", "problem": "Later."})
    await record.end_first_look(first, failed)  # it is over, so this changes nothing
    cut_off = await record.begin_first_look(first, route, "abc", ["3"])
    assert await record.first_looks(first) == [
        done,
        FirstLook(look_id=cut_off, fingerprint="abc", section_ids=("3",)),
    ]
    assert await record.first_looks(second) == []
    passed_on = PassedOn(compared_with=None, sections=(), left_out=("1",))
    await record.take_route(first, route.model_copy(update={"step": "filing"}), passed_on)


async def check_notes(record: JobRecord, first: str, second: str) -> None:
    """A note stays as it was written until one with the same key replaces it. There is a most."""

    async def kept() -> list[tuple[str, str, str]]:
        return [(n.key, n.document_id, n.text) for n in await record.notes()]

    assert await kept() == []
    longest = "<" * LONGEST_NOTE
    await record.save_note(first, NewNote(key="a", text=longest))
    await record.save_note(first, NewNote(key="b", text="Two"))
    for _ in range(2):  # a worker that doesn't know whether it worked does it again
        await record.save_note(second, NewNote(key="a", text="One"))
    assert await kept() == [("b", first, "Two"), ("a", second, "One")]  # the newest last
    for number in range(MOST_NOTES - 2):
        await record.save_note(first, NewNote(key=f"n{number}", text="More"))
    with pytest.raises(CannotNote, match="The oldest are b, a, n0"):
        await record.save_note(first, NewNote(key="too-many", text="More"))
    await record.save_note(first, NewNote(key="b", text="Again"))
    assert len(await kept()) == MOST_NOTES
    assert (await kept())[-1] == ("b", first, "Again")


async def check_loan_book(
    loan_book: LoanBook,
    agent: AgentRunner,
    filings: JobFilings,
    analyst: Actor,
    approver: Actor,
) -> None:
    """A proposal writes nothing, its approval does, and the record names the approver."""
    loan_id, today = "tiny-loan", dt.date(2026, 12, 28)
    assert loan_id in {loan.loan_id for loan in await loan_book.list_loans()}

    tracked = await loan_book.get_tracked_terms(loan_id)
    assert {"all", "initial"} == {facility.facility_id for facility in tracked.facilities}

    first = (await go_through(agent, loan_book, filings, analyst, uuid4(), loan_id))[0]
    assert first in await loan_book.get_change_sets(loan_id, status="pending")
    assert {line.term_key for line in first.lines} <= {term.term_key for term in tracked.terms}
    assert await loan_book.get_terms(loan_id, today) == []

    await check_approval_book(loan_book, loan_book, approver)
    terms = await loan_book.get_terms(loan_id, today)
    assert {t.term_key for t in terms} == {line.term_key for line in first.lines}
    assert {t.approved_by_name for t in terms} == {approver.name}
    assert {t.source_quote for t in terms} == {line.source_quote for line in first.lines}
    for term in terms:
        history = await loan_book.get_term_history(loan_id, term.facility_id, term.term_key)
        assert history == [term]
    assert await loan_book.get_term_history(loan_id, "initial", "no_such_term") == []


async def check_approval_book(book: ApprovalBook, record: LoanBook, approver: Actor) -> None:
    """The oldest pending proposal can be read, approved once, and found in the record."""
    loan_id, today = "tiny-loan", dt.date(2026, 12, 28)
    first, *others = await book.get_change_sets(loan_id, status="pending")
    assert first.payload_sha256 is not None
    decision = Decision(
        change_set_id=first.change_set_id,
        payload_sha256=first.payload_sha256,
        lines=tuple(LineDecision(change_id=x.change_id, is_approved=True) for x in first.lines),
    )
    with pytest.raises(Refused) as refused:
        await book.decide_change_set(approver, decision.model_copy(update={"lines": ()}))
    assert refused.value.code == "decision_incomplete"
    assert await record.get_terms(loan_id, today) == []

    assert await book.renew_change_set(approver, first.change_set_id) == first  # it has time left
    with pytest.raises(Refused) as refused:
        await book.renew_change_set(approver, uuid4())
    assert refused.value.code == "not_found"

    result = await book.decide_change_set(approver, decision)
    assert {line.status for line in result.lines} == {"applied"}
    assert await book.decide_change_set(approver, decision) == result
    assert await book.get_change_sets(loan_id, status="decided") != []
    assert len(await book.get_change_sets(loan_id, status="pending")) == len(others)
    terms = await record.get_terms(loan_id, today)
    assert {t.approved_by_name for t in terms} == {approver.name}


async def check_job_queue(
    queue: JobQueue, engine: AsyncEngine, waiting: Callable[[], Awaitable[list[tuple[str, UUID]]]]
) -> None:
    """An entry is there exactly when the transaction that it was written in is."""
    run, withdrawal, lost = uuid4(), uuid4(), uuid4()
    async with engine.connect() as conn:
        await queue.put_run(conn, lost)
        await queue.put_withdrawal(conn, lost)
        assert await waiting() == []  # nobody else sees it yet
        await conn.rollback()
    async with engine.begin() as conn:
        await queue.put_run(conn, run)
        await queue.put_withdrawal(conn, withdrawal)
    assert sorted(await waiting()) == [("run_job", run), ("withdraw_proposals", withdrawal)]


async def check_token_source(source: TokenSource, person: Actor) -> None:
    """Gives a token of this person for the server that is asked for, which lasts long enough."""
    tokens = {server: await source.token(server) for server in RESOURCES}
    assert {token.actor for token in tokens.values()} == {person}
    assert tokens["filings"].value != tokens["loanbook"].value
    for server in RESOURCES:
        lasting = await source.token(server, good_for=dt.timedelta(minutes=20))
        assert lasting.expires_at - dt.datetime.now(dt.UTC) >= dt.timedelta(minutes=20)
        assert lasting.value.get_secret_value() not in repr(lasting)
        source.drop(server, lasting)  # refused by the server, so the next one is another
        assert (await source.token(server)).expires_at >= lasting.expires_at
        source.drop(server, tokens[server])  # an old one that isn't in use any more


async def check_oauth_store(store: OAuthStore) -> None:
    """The MCP SDK's own Protocol. It says more about it in ``OAuthStore`` than is checked here."""
    context = AuthContext(user_id=uuid4().hex, server_url=RESOURCES["filings"])
    key = StoreKey(kind="tokens", context=context)
    other = StoreKey(kind="tokens", context=replace(context, account="another browser"))
    assert await store.get(key) is None
    assert not await store.compare_and_set(key, "something", "new", None)
    assert await store.compare_and_set(key, None, "first", None)
    assert not await store.compare_and_set(key, None, "too late", None)
    assert await store.get(key) == "first"
    assert await store.get(other) is None

    changes = [store.compare_and_set(key, "first", f"second {n}", 60) for n in range(8)]
    changed = await asyncio.gather(*changes)
    assert changed.count(True) == 1
    assert await store.get(key) == f"second {changed.index(True)}"
    begun = await asyncio.gather(
        *(store.compare_and_set(other, None, f"first {n}", None) for n in range(8))
    )
    assert begun.count(True) == 1

    assert await store.compare_and_set(key, await store.get(key), "short", 1)
    assert await store.compare_and_set(other, await store.get(other), None, None)
    assert await store.get(other) is None
    await asyncio.sleep(1.1)
    assert await store.get(key) is None  # it has run out, which is the same as not there
    assert not await store.compare_and_set(key, "short", "late", None)
    assert await store.compare_and_set(key, None, "again", None)
    assert await store.get(key) == "again"
