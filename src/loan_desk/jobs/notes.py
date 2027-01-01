"""The agent's notes in the database. They belong to one job, and no other job sees them.

Only for a caller that has locked the job's row, so that a worker that was replaced can't write and
two notes at once can't both be the last one that there is room for.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.agent.memory import NewNote, Note, check_room


async def notes_of(conn: AsyncConnection, job_id: UUID) -> Sequence[Note]:
    """The oldest first."""
    rows = await conn.execute(
        text(
            """
            SELECT note_key AS key, document_id, note AS text, saved_at FROM desk.job_notes
            WHERE job_id = :job_id ORDER BY saved_at, note_key
            """
        ),
        {"job_id": job_id},
    )
    return [Note.model_validate(dict(row)) for row in rows.mappings()]


async def save_note(conn: AsyncConnection, job_id: UUID, document_id: str, note: NewNote) -> None:
    """Safe to repeat. Raises CannotNote."""
    check_room(await notes_of(conn, job_id), note)
    await conn.execute(
        text(
            """
            INSERT INTO desk.job_notes (job_id, note_key, document_id, note)
            VALUES (:job_id, :key, :document_id, :note)
            ON CONFLICT (job_id, note_key) DO UPDATE
              SET document_id = excluded.document_id, note = excluded.note,
                  saved_at = clock_timestamp()
            """
        ),
        {"job_id": job_id, "key": note.key, "document_id": document_id, "note": note.text},
    )
