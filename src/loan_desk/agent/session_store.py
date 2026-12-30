"""The agent's transcripts in Postgres, behind the Agent SDK's own ``SessionStore`` Protocol.

They only save work. A new worker can resume the conversation of the one that was killed, but if a
transcript is lost, the agent starts a new conversation from the state of the job.

Ported from github.com/seanreed1111/claude-agent-sdk-walkthrough at
204f974671c9bee318a2870b378cc8cc99e499eb, posts/05-serve-many-users/src/dep_doctor/transcripts.py.
Changed: Postgres instead of SQLite, a job instead of a user, and only the job's newest run can add
to it.
"""

import json
from uuid import UUID

from claude_agent_sdk import SessionKey, SessionStoreEntry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.jobs.states import lock_job


class PostgresSessionStore:
    """One job's transcripts, for one run. It can't see those of another job.

    ``append`` and ``load`` are all that a resume needs. The SDK does without the other methods.
    """

    def __init__(self, engine: AsyncEngine, job_id: UUID, epoch: int) -> None:
        self._engine = engine
        self._job_id = job_id
        self._epoch = epoch

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        rows = [
            {
                **self._where(key),
                "uuid": entry.get("uuid"),
                "kind": entry["type"],
                "entry": json.dumps(entry),
            }
            for entry in entries
            # The conversation's running total. A run that finds one adds its own cost to it, and
            # what the job has spent would be counted twice.
            if entry["type"] != "cost-state"
        ]
        if not rows:
            return
        async with self._engine.begin() as conn:
            await lock_job(conn, self._job_id, epoch=self._epoch)
            # The SDK repeats a batch that failed, and then a part of it may be there already.
            await conn.execute(
                text(
                    """
                    INSERT INTO desk.session_entries
                      (job_id, project_key, session_id, subpath, uuid, kind, entry)
                    VALUES
                      (:job_id, :project_key, :session_id, :subpath, :uuid, :kind,
                       CAST(:entry AS json))
                    ON CONFLICT (job_id, project_key, session_id, subpath, uuid) DO NOTHING
                    """
                ),
                rows,
            )

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        async with self._engine.connect() as conn:
            rows = await conn.scalars(
                text(
                    """
                    SELECT CAST(entry AS text) FROM desk.session_entries
                    WHERE job_id = :job_id AND project_key = :project_key
                      AND session_id = :session_id AND subpath = :subpath
                    ORDER BY entry_no
                    """
                ),
                self._where(key),
            )
            return [json.loads(row) for row in rows] or None

    def _where(self, key: SessionKey) -> dict[str, object]:
        return {
            "job_id": self._job_id,
            "project_key": key["project_key"],
            "session_id": key["session_id"],
            "subpath": key.get("subpath", ""),
        }


async def has_messages(conn: AsyncConnection, job_id: UUID, session_id: UUID) -> bool:
    """Is there anything to resume? The SDK's notes about a session alone don't count."""
    return bool(
        await conn.scalar(
            text(
                """
                SELECT EXISTS (
                  SELECT FROM desk.session_entries
                  WHERE job_id = :job_id AND session_id = :session_id
                    AND kind IN ('user', 'assistant')
                )
                """
            ),
            {"job_id": job_id, "session_id": str(session_id)},
        )
    )
