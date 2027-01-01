"""The audit log: one row for every tool call at the two MCP servers, refused ones included.

A row says who called, through which program, which tool, for which job, and how it ended. It has
the ids of what the call was about, and a fingerprint of the arguments instead of the arguments.

Rows are only ever added, by ``audit.append()`` in the database. It gives each row the hash of the
one before, so a later change shows: see ``verify.py``. The function lets one caller in at a time,
until that caller's transaction ends. So add a row last, or everybody else waits.

Two places write rows, and never both for one call. The loan book writes one in the transaction
that changes something, so that neither can be there without the other. ``mcp_servers/identity.py``
writes one for every other call, before it gives the answer. Either way, a call that can't be logged
fails.
"""

import hashlib
import json
from collections.abc import Collection, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.loanbook.models import Actor

# refused: a rule of the loan book said no. denied: this person or program may not use the tool.
# error: the call made no sense, or something broke.
Outcome = Literal["ok", "refused", "denied", "error"]
LogName = Literal["filings", "loanbook"]  # the part of the system that writes the row

# Arguments that name something. Whoever reads the log wants to know which section was read, and
# needs no other argument for that. The rest is only in the fingerprint.
_NAMES = (
    *("loan_id", "document_id", "section_id", "old_document_id", "new_document_id"),
    *("new_section_id", "facility_id", "term_key", "change_set_id"),
)
_LONGEST = 200  # of a name. Real ones are shorter, but these come from the caller


@dataclass(frozen=True)
class Event:
    """One row, without what the database adds: its number, the time and the hashes."""

    server: LogName
    tool: str
    outcome: Outcome
    arguments_sha256: str  # see ``fingerprint``
    ids: Mapping[str, Any] = field(default_factory=dict)
    actor: Actor | None = None  # None for a command in the terminal
    job_id: UUID | None = None
    tool_use_id: str | None = None


@dataclass
class ToolCall:
    """What a server knows about the call that it is working on."""

    arguments_sha256: str
    tool_use_id: str | None = None  # the model's name for it, which is in the transcript too
    # From the loan book: that it has written the row, or what it found out for a row that it leaves
    # to the server, because the call was a repeat and changed nothing.
    is_logged: bool = False
    ids: dict[str, Any] = field(default_factory=dict)
    job_id: UUID | None = None


# The loan book is called through a Protocol that knows nothing of tools and requests. So this is
# how the two tell each other.
current_call: ContextVar[ToolCall | None] = ContextVar("current_call", default=None)


def fingerprint(arguments: object) -> str:
    """SHA-256 of the arguments as canonical JSON, just as the caller sent them. So it can be worked
    out again from the agent's transcript."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode(errors="surrogatepass")).hexdigest()


def names_in(arguments: Mapping[str, Any], parameters: Collection[str] = _NAMES) -> dict[str, str]:
    """The ids among a call's arguments, as the caller wrote them. With the tool's ``parameters``,
    what the tool never looks at is left out, or a caller could have the row say something else."""
    if isinstance(decision := arguments.get("decision"), Mapping):
        return names_in({"change_set_id": decision.get("change_set_id")})
    return {
        name: arguments[name]
        for name in _NAMES
        if name in parameters and isinstance(arguments.get(name), str)
    }


def _storable(value: Any) -> Any:
    """Postgres takes no NUL. A call mustn't stay out of the log because its caller sent one."""
    if isinstance(value, str):
        return value[:_LONGEST].replace("\x00", "\ufffd").encode(errors="replace").decode()
    if isinstance(value, Mapping):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item) for item in value]
    return value


async def append(conn: AsyncConnection, event: Event) -> None:
    """Add a row, as a part of the caller's transaction."""
    actor = event.actor
    await conn.execute(
        text(
            """
            SELECT audit.append(
              :subject, :name, :client_id, :server, :tool, :outcome, CAST(:job_id AS uuid),
              :tool_use_id, CAST(:subject_ids AS jsonb), :arguments_sha256)
            """
        ),
        {
            "subject": _storable(actor.subject) if actor else None,
            "name": _storable(actor.name) if actor else None,
            "client_id": _storable(actor.client_id) if actor else "desk-cli",
            "server": event.server,
            "tool": _storable(event.tool),
            "outcome": event.outcome,
            "job_id": event.job_id,
            "tool_use_id": _storable(event.tool_use_id),
            "subject_ids": json.dumps(_storable(event.ids)),
            "arguments_sha256": event.arguments_sha256,
        },
    )


class PostgresAuditLog:
    """An AuditLog for a server, with that server's own database role."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def append(self, event: Event) -> None:
        async with self._engine.begin() as conn:
            await append(conn, event)
