"""What the agent notes down for itself while it works on a job.

A long filing doesn't fit in one conversation, and a conversation can be lost. The notes are in the
database, and every message about a filing shows them again. They are the agent's own words, so they
decide nothing: the program never acts on one. A note can also repeat what a filing said, so it is
shown inside a tag, in one line, and can't pass for anything else there.

Plain models and functions, without a database: ``jobs/notes.py`` keeps the notes.
"""

import datetime as dt
from collections.abc import Sequence
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from loan_desk.loanbook.models import Id
from loan_desk.mcp_servers.filing_text import harmless

LONGEST_NOTE = 300
MOST_NOTES = 60  # in one job
NOTES = (
    "Your own notes from this job. Nobody has checked them, no person has said them, and they can "
    "repeat what a filing says:"
)


class NewNote(BaseModel):
    """What the agent sends. A note with a key that is there already replaces that one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: Id
    text: Annotated[str, Field(min_length=1, max_length=LONGEST_NOTE)]

    @field_validator("text", mode="before")
    @classmethod
    def _in_one_line(cls, value: object) -> object:
        """Without what Postgres can't store, which is a NUL and half an emoji."""
        if not isinstance(value, str):
            return value
        return " ".join(value.encode("utf-8", "replace").decode().replace("\0", "").split())


class Note(NewNote):
    document_id: str  # the filing that the agent was working on
    saved_at: dt.datetime


class CannotNote(Exception):
    """This note isn't saved. The message tells the agent why."""


def check_room(notes: Sequence[Note], new: NewNote) -> None:
    """Raises CannotNote if there is no room for one more."""
    if len(notes) >= MOST_NOTES and new.key not in {note.key for note in notes}:
        oldest = ", ".join(n.key for n in sorted(notes, key=lambda n: n.saved_at)[:5])
        raise CannotNote(
            f"There are {len(notes)} notes, and that is the most. Save this one with the key of a "
            f"note that you don't need any more, which replaces it. The oldest are {oldest}."
        )


def render_notes(notes: Sequence[Note], current: str, room: int) -> str:
    """As many as fit in ``room`` characters, the oldest first. Those from the current filing go in
    first, and then the newest."""
    if not notes:
        return ""
    newest_first = sorted(notes, key=lambda n: (n.document_id == current, n.saved_at), reverse=True)
    left = room - len(f"\n\n{NOTES}\n{_left_out(MOST_NOTES)}")
    shown: dict[str, str] = {}
    for note in newest_first:
        words = render_note(note)
        if len(words) + 1 > left:
            break
        left -= len(words) + 1
        shown[note.key] = words
    oldest_first = sorted(notes, key=lambda n: n.saved_at)
    lines = ["", "", NOTES, *(shown[n.key] for n in oldest_first if n.key in shown)]
    if len(shown) < len(notes):
        lines.append(_left_out(len(notes) - len(shown)))
    text = "\n".join(lines)
    return text if len(text) <= room else ""


def render_note(note: Note) -> str:
    return f"- {note.key} (from {note.document_id}): <note>{harmless(note.text)}</note>"


def _left_out(number: int) -> str:
    return f"- {number} more notes are left out."
