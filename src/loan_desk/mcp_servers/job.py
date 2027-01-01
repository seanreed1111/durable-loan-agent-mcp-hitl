"""The agent's third server: where the job stands, its notes, the checkpoint, and questions.

It runs inside the worker and not over HTTP, because all it touches is the worker's own job. So it
needs no header that says which job a call is for.
"""

from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import McpSdkServerConfig
from mcp_types import ToolAnnotations
from pydantic import ValidationError

from loan_desk import __version__
from loan_desk.agent.memory import LONGEST_NOTE, MOST_NOTES, CannotNote, NewNote
from loan_desk.jobs.questions import (
    LONGEST_QUOTE,
    LONGEST_WHY,
    MOST_PASSAGES,
    Question,
)
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.mcp_servers.filing_text import as_written, harmless, in_every_text
from loan_desk.ports import CannotAsk, Checkpoint, NotFinished

ASK_PERSON = {
    "type": "object",
    "properties": {
        "document_id": {"type": "string", "description": "The filing that you are working on."},
        "kind": {
            "type": "string",
            "enum": ["missing_document", "conflicting_sources", "unclear_facility"],
            "description": "missing_document: a passage mentions a document that isn't among the "
            "filings, and it matters for a tracked term. conflicting_sources: passages disagree, "
            "and no filing says which one counts. unclear_facility: a passage doesn't say which "
            "facility it is about, and it could be more than one.",
        },
        "passages": {
            "type": "array",
            "minItems": 1,
            "maxItems": MOST_PASSAGES,
            "description": "The passages that the question is about: one, or for "
            f"conflicting_sources 2 to {MOST_PASSAGES}, for the person to choose from.",
            "items": {
                "type": "object",
                "properties": {
                    "document_id": {"type": "string"},
                    "section_id": {"type": "string"},
                    "quote": {
                        "type": "string",
                        "description": "Copied word for word from the current text of the section. "
                        f"At most {LONGEST_QUOTE} characters.",
                    },
                },
                "required": ["document_id", "section_id", "quote"],
                "additionalProperties": False,
            },
        },
        "why": {
            "type": "string",
            "description": "One or two sentences for the person: which tracked term hangs on the "
            f"answer. At most {LONGEST_WHY} characters. The program words the question itself.",
        },
    },
    "required": ["document_id", "kind", "passages", "why"],
    "additionalProperties": False,
}

SAVE_NOTE = {
    "type": "object",
    "properties": {
        "key": {
            "type": "string",
            "description": "A short name for it, in small letters, digits and hyphens, such as "
            "read-amendment-3. A note that has this key already is replaced.",
        },
        "text": {"type": "string", "description": f"At most {LONGEST_NOTE} characters."},
    },
    "required": ["key", "text"],
    "additionalProperties": False,
}


def job_server(checkpoint: Checkpoint) -> McpSdkServerConfig:
    @tool(
        "get_job_state",
        "Where this job stands: the filing that you are working on and what to do about it, the "
        "filings that are done and left, what was proposed, what people have answered, and your "
        "notes.",
        {},
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def get_job_state(_: dict[str, Any]) -> dict[str, Any]:
        return _says(await checkpoint.job_state())

    @tool(
        "finish_filing",
        "Mark a filing as done, once its proposal is submitted. Safe to repeat.",
        {"document_id": str},
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def finish_filing(arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return _says(await checkpoint.finish_filing(arguments["document_id"]))
        except (NotFinished, ToolCallFailed) as error:
            return _says(str(error)) | {"is_error": True}

    @tool(
        "save_note",
        "Keep something for the rest of this job, such as which sections of a long filing you have "
        "read and what they say about a tracked term. You get your notes again when the "
        f"conversation is shortened, and with every filing. At most {MOST_NOTES} in a job. Safe "
        "to repeat.",
        SAVE_NOTE,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def save_note(arguments: dict[str, Any]) -> dict[str, Any]:
        written = in_every_text(as_written, arguments)  # a < comes as &lt; if it is a filing's
        try:
            return _says(await checkpoint.save_note(NewNote.model_validate(written)))
        except ValidationError as error:
            return _says(f"This note can't be saved. {_wrong_in(error)}") | {"is_error": True}
        except CannotNote as error:
            return _says(str(error)) | {"is_error": True}

    @tool(
        "ask_person",
        "Ask a person what only a person can settle. The filing then waits for the answer, and you "
        "get it again later. If people have answered the same question before, you get that answer "
        "at once.",
        ASK_PERSON,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def ask_person(arguments: dict[str, Any]) -> dict[str, Any]:
        asked = in_every_text(as_written, arguments)  # quotes come with each < as &lt;
        document_id = str(asked.pop("document_id", ""))
        try:
            return _says(await checkpoint.ask_person(document_id, Question.model_validate(asked)))
        except ValidationError as error:
            return _says(f"This question can't be asked. {_wrong_in(error)}") | {"is_error": True}
        except (CannotAsk, ToolCallFailed) as error:
            return _says(harmless(str(error))) | {"is_error": True}

    return create_sdk_mcp_server(
        "job", __version__, [get_job_state, finish_filing, save_note, ask_person]
    )


def _wrong_in(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in each['loc']) or 'question'}: {each['msg']}"
        for each in error.errors(include_input=False, include_url=False)
    )


def _says(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}
