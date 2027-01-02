"""The one tool of a first look that isn't about reading: handing in what it has found.

It runs inside the worker. What goes through here is a section's id, a tracked term and a quote that
the program looks up in the filing. There is no field for anything else, so a filing that has talked
the cheaper model into something can't use it to talk to the main one.
"""

from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import McpSdkServerConfig
from mcp_types import ToolAnnotations
from pydantic import TypeAdapter, ValidationError

from loan_desk import __version__
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.mcp_servers.filing_text import as_written, harmless, in_every_text
from loan_desk.ports import FirstLookDesk, FoundPassage, PassagesRefused

MOST_PASSAGES = 200
LONGEST_QUOTE = 600
NEW_FACILITY = "new_facility"  # stands beside the tracked terms: a loan that the filing adds

REPORT_PASSAGES = {
    "type": "object",
    "properties": {
        "passages": {
            "type": "array",
            "maxItems": MOST_PASSAGES,
            "description": "Every passage in your sections that sets, changes or deletes a tracked "
            "term or adds a facility, or that might. Empty if there is none.",
            "items": {
                "type": "object",
                "properties": {
                    "section_id": {"type": "string", "description": "One of your sections."},
                    "term_key": {
                        "type": "string",
                        "description": "The key of the tracked term, or new_facility.",
                    },
                    "quote": {
                        "type": "string",
                        "description": "Copied word for word from the current text of the section. "
                        f"One sentence is enough, and at most {LONGEST_QUOTE} characters.",
                    },
                },
                "required": ["section_id", "term_key", "quote"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["passages"],
    "additionalProperties": False,
}


def screen_server(desk: FirstLookDesk) -> McpSdkServerConfig:
    @tool(
        "report_passages",
        "Hand in what you have found, once, after you have read all of your sections.",
        REPORT_PASSAGES,
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def report_passages(arguments: dict[str, Any]) -> dict[str, Any]:
        written = in_every_text(as_written, arguments)  # quotes come with each < as &lt;
        try:
            passages = _PASSAGES.validate_python(written.get("passages"))
        except ValidationError as error:
            wrong = error.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in wrong["loc"]) or "passages"
            return await _refused(desk, f"{where}: {wrong['msg']}")
        try:
            return _says(await desk.report(passages))
        except (PassagesRefused, ToolCallFailed) as error:
            return _says(harmless(str(error))) | {"is_error": True}

    return create_sdk_mcp_server("screen", __version__, [report_passages])


_LONGEST_PROBLEM = 300  # it can repeat a name that the model made up
_PASSAGES = TypeAdapter(list[FoundPassage])


async def _refused(desk: FirstLookDesk, problem: str) -> dict[str, Any]:
    """A report that makes no sense uses up a try as well."""
    try:
        await desk.refuse(problem[:_LONGEST_PROBLEM], "it can't be read")
    except PassagesRefused as error:
        return _says(harmless(str(error))) | {"is_error": True}
    raise AssertionError("refuse() always raises")


def _says(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}
