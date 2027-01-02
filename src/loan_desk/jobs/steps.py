"""How far a job is, filing by filing. This is the checkpoint.

A step is done once the loan book has the agent's proposal for that filing. The next worker starts
at the first step that isn't done, whatever happened to the one before it.
"""

import datetime as dt
import json
from collections.abc import Collection, Sequence
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import structlog
from claude_agent_sdk import InMemorySessionStore, SessionStore
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.agent.memory import NewNote, Note, check_room
from loan_desk.agent.session_store import PostgresSessionStore, has_messages
from loan_desk.jobs import forms, notes
from loan_desk.jobs.events import add_event
from loan_desk.jobs.questions import FacilityChoice, Form, Question
from loan_desk.jobs.spend import SpendLimits, record_use
from loan_desk.jobs.states import Job, lock_job, storable
from loan_desk.jobs.transactions import write
from loan_desk.loanbook.models import ChangeSet
from loan_desk.ports import (
    CannotAsk,
    Filing,
    FirstLook,
    ModelUse,
    PassedOn,
    Route,
    Session,
    Step,
)

# A model keeps the start of a conversation in its cache for five minutes. After that, resuming
# costs more than starting again from the state of the job, and only the state is sure to be right.
RESUMES_WITHIN = dt.timedelta(minutes=5)

logger = structlog.get_logger()


async def load_steps(conn: AsyncConnection, job_id: UUID) -> Sequence[Step]:
    """In filing order. One with an open question is blocked."""
    rows = await conn.execute(
        text(
            """
            SELECT document_id, attempts, problem, change_set_id, changes,
                   CASE WHEN state <> 'done' AND EXISTS (
                     SELECT FROM desk.forms f
                     WHERE f.job_id = s.job_id AND f.document_id = s.document_id
                       AND f.state = 'open') THEN 'blocked' ELSE state END AS state
            FROM desk.job_steps s
            WHERE job_id = :job_id ORDER BY document_order, document_id
            """
        ),
        {"job_id": job_id},
    )
    return [Step.model_validate(dict(row)) for row in rows.mappings()]


async def leave_step(conn: AsyncConnection, job_id: UUID, *, uses_up_try: bool = True) -> None:
    """The run is over. A filing that it was in the middle of is still to be done."""
    await conn.execute(
        text(
            """
            UPDATE desk.job_steps
            SET state = 'pending', attempts = attempts - :given_back
            WHERE job_id = :job_id AND state = 'running'
            """
        ),
        {"job_id": job_id, "given_back": int(not uses_up_try)},
    )


async def give_new_tries(conn: AsyncConnection, job_id: UUID) -> None:
    """A person has looked at a failed job and resumed it."""
    await conn.execute(
        text(
            """
            UPDATE desk.job_steps SET attempts = 0, problem = NULL
            WHERE job_id = :job_id AND state <> 'done'
            """
        ),
        {"job_id": job_id},
    )


class PostgresJobRecord:
    """A JobRecord for one claim of a job. Once somebody else has the job, all of it raises
    LeaseLost, but for writing down what a model has used."""

    def __init__(self, engine: AsyncEngine, job: Job, limits: SpendLimits) -> None:
        self._engine = engine
        self._job = job
        self._limits = limits
        self._notes_from: dt.datetime | None = None  # older ones are forgotten
        self._route_id: UUID | None = None  # what a model uses now counts as used on this one
        # The cast is for the type checker, which wants the Protocol's optional methods too.
        self.transcripts = cast(
            SessionStore, PostgresSessionStore(engine, job.job_id, job.lease_epoch)
        )

    async def plan(self, filings: Sequence[Filing]) -> None:
        async def plan(conn: AsyncConnection) -> None:
            await forms.close_answered_elsewhere(conn, await self._lock(conn))
            for filing in filings:
                await conn.execute(
                    text(
                        """
                        INSERT INTO desk.job_steps (job_id, document_id, document_order)
                        VALUES (:job_id, :document_id, :document_order)
                        ON CONFLICT (job_id, document_id)
                          DO UPDATE SET document_order = excluded.document_order
                        """
                    ),
                    {
                        "job_id": self._job.job_id,
                        "document_id": filing.document_id,
                        "document_order": filing.document_order,
                    },
                )

        await write(self._engine, plan)

    async def steps(self) -> Sequence[Step]:
        return await write(self._engine, lambda conn: load_steps(conn, self._job.job_id))

    async def usd_left(self, document_id: str) -> Decimal | None:
        return await write(
            self._engine, lambda conn: self._limits.check(conn, self._job.job_id, document_id)
        )

    async def begin(self, document_id: str, attempt: int) -> Session:
        fresh = uuid4()

        async def begin(conn: AsyncConnection) -> Session:
            job = await self._lock(conn)
            is_new = await conn.scalar(
                text(
                    """
                    UPDATE desk.job_steps
                    SET state = 'running', attempts = :attempt,
                        started_at = coalesce(started_at, now())
                    WHERE job_id = :job_id AND document_id = :document_id
                      AND (state <> 'running' OR attempts <> :attempt)
                    RETURNING true
                    """
                ),
                {"job_id": job.job_id, "document_id": document_id, "attempt": attempt},
            )
            session = await self._choose_session(conn, job, fresh)
            if is_new:
                await add_event(
                    conn,
                    job.job_id,
                    "filing_started",
                    document_id=document_id,
                    attempt=attempt,
                    resumes_conversation=session.is_resumed,
                )
            return session

        return await write(self._engine, begin)

    async def _choose_session(self, conn: AsyncConnection, job: Job, fresh: UUID) -> Session:
        if job.session_id == fresh:  # chosen before, and only the answer got lost
            return Session(fresh, is_resumed=False)
        if job.session_id is not None and await self._is_warm(conn):
            if await has_messages(conn, job.job_id, job.session_id):
                return Session(job.session_id, is_resumed=True)
            await add_event(conn, job.job_id, "conversation_lost")
            logger.warning("conversation_lost", job_id=str(job.job_id))
        await self._set_session(conn, fresh)
        return Session(fresh, is_resumed=False)

    async def _is_warm(self, conn: AsyncConnection) -> bool:
        """A first look is another conversation, with a cache of its own."""
        last = await conn.scalar(
            text(
                """
                SELECT max(u.started_at)
                FROM desk.model_usage u LEFT JOIN desk.model_routes r USING (route_id)
                WHERE u.job_id = :job_id AND r.step IS DISTINCT FROM 'first_look'
                """
            ),
            {"job_id": self._job.job_id},
        )
        return last is not None and self._limits.clock.now() - last < RESUMES_WITHIN

    async def _set_session(self, conn: AsyncConnection, session_id: UUID | None) -> None:
        await conn.execute(
            text("UPDATE desk.jobs SET session_id = :session_id WHERE job_id = :job_id"),
            {"session_id": session_id, "job_id": self._job.job_id},
        )

    async def forget_session(self) -> None:
        async def forget(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await self._set_session(conn, None)

        await write(self._engine, forget)

    async def reopen(self, document_id: str, reason: str) -> None:
        async def reopen(conn: AsyncConnection) -> None:
            await self._lock(conn)
            is_new = await conn.scalar(
                text(
                    """
                    UPDATE desk.job_steps SET state = 'pending', attempts = 0, problem = NULL
                    WHERE job_id = :job_id AND document_id = :document_id AND state = 'done'
                    RETURNING true
                    """
                ),
                {"job_id": self._job.job_id, "document_id": document_id},
            )
            if is_new:
                await add_event(
                    conn,
                    self._job.job_id,
                    "filing_reopened",
                    document_id=document_id,
                    reason=reason,
                )

        await write(self._engine, reopen)

    async def start_over(self, *, keep: Collection[str]) -> None:
        self._notes_from = self._job.updated_at  # when this run claimed the job

        async def start_over(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await self._set_session(conn, None)
            were_done = await conn.scalars(
                text(
                    """
                    UPDATE desk.job_steps s
                    SET state = 'pending', problem = NULL, change_set_id = NULL, changes = NULL
                    FROM (SELECT document_id, state FROM desk.job_steps
                          WHERE job_id = :job_id FOR UPDATE) old
                    WHERE s.job_id = :job_id AND s.document_id = old.document_id
                      AND NOT s.document_id = ANY(:keep)
                    RETURNING CASE WHEN old.state = 'done' THEN s.document_id END
                    """
                ),
                {"job_id": self._job.job_id, "keep": list(keep)},
            )
            for document_id in sorted(filter(None, were_done)):
                await add_event(
                    conn,
                    self._job.job_id,
                    "filing_reopened",
                    document_id=document_id,
                    reason="this worker skips checkpoints, so the job begins again",
                )

        await write(self._engine, start_over)

    async def note_problem(self, document_id: str, problem: str) -> None:
        async def note(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await conn.execute(
                text(
                    """
                    UPDATE desk.job_steps SET state = 'pending', problem = :problem
                    WHERE job_id = :job_id AND document_id = :document_id
                    """
                ),
                {
                    "job_id": self._job.job_id,
                    "document_id": document_id,
                    "problem": storable(problem),
                },
            )

        await write(self._engine, note)

    async def finish(self, change_set: ChangeSet) -> None:
        async def finish(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await forms.close_open(
                conn,
                self._job.job_id,
                "The agent has submitted something for this filing without the answer.",
                document_id=change_set.document_id,
            )
            is_new = await conn.scalar(
                text(
                    """
                    UPDATE desk.job_steps
                    SET state = 'done', problem = NULL, finished_at = now(),
                        change_set_id = :change_set_id, changes = :changes
                    WHERE job_id = :job_id AND document_id = :document_id
                      AND (state <> 'done' OR change_set_id IS DISTINCT FROM :change_set_id)
                    RETURNING true
                    """
                ),
                {
                    "job_id": self._job.job_id,
                    "document_id": change_set.document_id,
                    "change_set_id": change_set.change_set_id,
                    "changes": len(change_set.lines),
                },
            )
            if is_new:
                await add_event(
                    conn,
                    self._job.job_id,
                    "filing_submitted",
                    document_id=change_set.document_id,
                    change_set_id=str(change_set.change_set_id),
                    changes=len(change_set.lines),
                )

        await write(self._engine, finish)

    async def drop(self, document_id: str) -> None:
        async def drop(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await forms.close_open(
                conn,
                self._job.job_id,
                "Another job has settled this filing.",
                document_id=document_id,
            )
            await conn.execute(
                text(
                    """
                    DELETE FROM desk.job_steps
                    WHERE job_id = :job_id AND document_id = :document_id AND state <> 'done'
                    """
                ),
                {"job_id": self._job.job_id, "document_id": document_id},
            )

        await write(self._engine, drop)

    async def ask(
        self, document_id: str, question: Question, facilities: Sequence[FacilityChoice]
    ) -> Form:
        async def ask(conn: AsyncConnection) -> Form:
            return await forms.ask(conn, await self._lock(conn), document_id, question, facilities)

        return await write(self._engine, ask)

    async def forms(self) -> Sequence[Form]:
        return await write(self._engine, lambda conn: forms.known_to(conn, self._job))

    async def save_note(self, document_id: str, note: NewNote) -> None:
        async def save(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await notes.save_note(conn, self._job.job_id, document_id, note)

        await write(self._engine, save)

    async def notes(self) -> Sequence[Note]:
        kept = await write(self._engine, lambda conn: notes.notes_of(conn, self._job.job_id))
        return [n for n in kept if self._notes_from is None or n.saved_at >= self._notes_from]

    async def take_route(
        self, document_id: str, route: Route, passed_on: PassedOn | None = None
    ) -> None:
        route_id = uuid4()

        async def take(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await self._add_route(conn, route_id, document_id, route, passed_on)

        await write(self._engine, take)
        self._route_id = route_id

    async def _add_route(
        self,
        conn: AsyncConnection,
        route_id: UUID,
        document_id: str,
        route: Route,
        passed_on: PassedOn | None = None,
    ) -> None:
        """Safe to repeat."""
        await conn.execute(
            text(
                """
                INSERT INTO desk.model_routes
                  (route_id, job_id, document_id, attempt, step, model, effort, reason, passed_on)
                VALUES
                  (:route_id, :job_id, :document_id, :attempt, :step, :model, :effort, :reason,
                   CAST(:passed_on AS jsonb))
                ON CONFLICT (route_id) DO NOTHING
                """
            ),
            {
                "route_id": route_id,
                "job_id": self._job.job_id,
                "document_id": document_id,
                "attempt": self._job.attempts + 1,
                "passed_on": None if passed_on is None else passed_on.model_dump_json(),
                **route.model_dump(),
            },
        )

    async def begin_first_look(
        self, document_id: str, route: Route, fingerprint: str, section_ids: Sequence[str]
    ) -> UUID:
        look_id = uuid4()

        async def begin(conn: AsyncConnection) -> None:
            await self._lock(conn)
            await self._add_route(conn, look_id, document_id, route)
            await conn.execute(
                text(
                    """
                    INSERT INTO desk.screenings (route_id, fingerprint, section_ids)
                    VALUES (:look_id, :fingerprint, :section_ids)
                    ON CONFLICT (route_id) DO NOTHING
                    """
                ),
                {
                    "look_id": look_id,
                    "fingerprint": fingerprint,
                    "section_ids": list(section_ids),
                },
            )

        await write(self._engine, begin)
        self._route_id = look_id
        return look_id

    async def end_first_look(self, document_id: str, look: FirstLook) -> None:
        async def end(conn: AsyncConnection) -> None:
            await self._lock(conn)
            problem = None if look.problem is None else storable(look.problem)
            is_new = await conn.scalar(
                text(
                    """
                    UPDATE desk.screenings
                    SET outcome = :outcome, passages = CAST(:passages AS jsonb), unread = :unread,
                        problem = :problem, ended_at = clock_timestamp()
                    WHERE route_id = :look_id AND outcome = 'begun'
                    RETURNING true
                    """
                ),
                {
                    "look_id": look.look_id,
                    "outcome": look.outcome,
                    "passages": json.dumps([p.model_dump() for p in look.passages]),
                    "unread": list(look.unread),
                    "problem": problem,
                },
            )
            if is_new:
                details = {"document_id": document_id, "sections": len(look.section_ids)}
                if look.outcome == "failed":
                    await add_event(
                        conn, self._job.job_id, "first_look_failed", problem=problem, **details
                    )
                else:
                    await add_event(
                        conn,
                        self._job.job_id,
                        "first_look_done",
                        passages=len(look.passages),
                        **details,
                    )

        await write(self._engine, end)

    async def first_looks(self, document_id: str) -> Sequence[FirstLook]:
        """A run that skips checkpoints forgets what earlier ones have found, but not that they
        were cut off, or a filing that brings the worker down would do so for ever."""

        async def read(conn: AsyncConnection) -> Sequence[FirstLook]:
            rows = await conn.execute(
                text(
                    """
                    SELECT s.route_id AS look_id, s.fingerprint, s.section_ids, s.outcome,
                           s.passages, s.unread, s.problem
                    FROM desk.screenings s JOIN desk.model_routes r USING (route_id)
                    WHERE r.job_id = :job_id AND r.document_id = :document_id
                      AND (s.outcome = 'begun' OR CAST(:since AS timestamptz) IS NULL
                           OR r.taken_at >= :since)
                    ORDER BY r.taken_at, r.route_id
                    """
                ),
                {
                    "job_id": self._job.job_id,
                    "document_id": document_id,
                    "since": self._notes_from,
                },
            )
            return [FirstLook.model_validate(dict(row)) for row in rows.mappings()]

        return await write(self._engine, read)

    async def model_used(self, use: ModelUse) -> None:
        job_id, attempt = self._job.job_id, self._job.attempts + 1
        route_id = self._route_id
        # Written down first, and also for a job that somebody else has by now: it has been used.
        await write(
            self._engine,
            lambda conn: record_use(
                conn, job_id, attempt, self._limits.model_source, use, route_id
            ),
        )
        await write(self._engine, lambda conn: self._limits.check(conn, job_id, use.document_id))

    async def _lock(self, conn: AsyncConnection) -> Job:
        return await lock_job(conn, self._job.job_id, epoch=self._job.lease_epoch)


class MemoryJobRecord:
    """A JobRecord that is gone with the program. For ``desk demo run``, which has no job in the
    database: repeating it is safe, because the loan book knows what was submitted."""

    def __init__(self) -> None:
        self.transcripts: SessionStore = InMemorySessionStore()
        self._steps: dict[str, Step] = {}
        self._session: UUID | None = None
        self._notes: dict[str, Note] = {}
        self._looks: dict[str, list[FirstLook]] = {}

    async def plan(self, filings: Sequence[Filing]) -> None:
        ordered = {f.document_id: Step(document_id=f.document_id, state="pending") for f in filings}
        self._steps = ordered | self._steps

    async def steps(self) -> Sequence[Step]:
        return list(self._steps.values())

    async def usd_left(self, document_id: str) -> Decimal | None:
        return None

    async def begin(self, document_id: str, attempt: int) -> Session:
        self._change(document_id, state="running", attempts=attempt)
        is_resumed = self._session is not None
        self._session = self._session or uuid4()
        return Session(self._session, is_resumed)

    async def forget_session(self) -> None:
        self._session = None

    async def reopen(self, document_id: str, reason: str) -> None:
        if self._steps[document_id].state == "done":
            self._change(document_id, state="pending", attempts=0, problem=None)

    async def start_over(self, *, keep: Collection[str]) -> None:
        self._session = None
        self._notes.clear()
        self._looks = {
            name: [look for look in looks if look.outcome == "begun"]
            for name, looks in self._looks.items()
        }
        for document_id in self._steps.keys() - set(keep):
            self._change(
                document_id, state="pending", problem=None, change_set_id=None, changes=None
            )

    async def note_problem(self, document_id: str, problem: str) -> None:
        self._change(document_id, state="pending", problem=problem)

    async def finish(self, change_set: ChangeSet) -> None:
        self._change(
            change_set.document_id,
            state="done",
            problem=None,
            change_set_id=change_set.change_set_id,
            changes=len(change_set.lines),
        )

    async def drop(self, document_id: str) -> None:
        self._steps.pop(document_id, None)

    async def ask(
        self, document_id: str, question: Question, facilities: Sequence[FacilityChoice]
    ) -> Form:
        raise CannotAsk("Nobody can be asked here: this run has no job. Say what you would ask.")

    async def forms(self) -> Sequence[Form]:
        return ()

    async def save_note(self, document_id: str, note: NewNote) -> None:
        check_room(await self.notes(), note)
        self._notes.pop(note.key, None)  # so that it is the newest
        self._notes[note.key] = Note(
            **note.model_dump(), document_id=document_id, saved_at=dt.datetime.now(dt.UTC)
        )

    async def notes(self) -> Sequence[Note]:
        return list(self._notes.values())

    async def take_route(
        self, document_id: str, route: Route, passed_on: PassedOn | None = None
    ) -> None: ...

    async def begin_first_look(
        self, document_id: str, route: Route, fingerprint: str, section_ids: Sequence[str]
    ) -> UUID:
        look = FirstLook(look_id=uuid4(), fingerprint=fingerprint, section_ids=tuple(section_ids))
        self._looks.setdefault(document_id, []).append(look)
        return look.look_id

    async def end_first_look(self, document_id: str, look: FirstLook) -> None:
        self._looks[document_id] = [
            look if (each.look_id, each.outcome) == (look.look_id, "begun") else each
            for each in self._looks[document_id]
        ]

    async def first_looks(self, document_id: str) -> Sequence[FirstLook]:
        return list(self._looks.get(document_id, ()))

    async def model_used(self, use: ModelUse) -> None: ...

    def _change(self, document_id: str, **changes: object) -> None:
        self._steps[document_id] = self._steps[document_id].model_copy(update=changes)
