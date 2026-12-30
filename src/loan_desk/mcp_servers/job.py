"""The agent's third server: where the job stands, and the checkpoint after each filing.

It runs inside the worker and not over HTTP, because all it touches is the worker's own job. So it
needs no header that says which job a call is for.
"""

from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import McpSdkServerConfig
from mcp_types import ToolAnnotations

from loan_desk import __version__
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.ports import Checkpoint, NotFinished


def job_server(checkpoint: Checkpoint) -> McpSdkServerConfig:
    @tool(
        "get_job_state",
        "Where this job stands: the filings that are done and left, and what was proposed.",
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

    return create_sdk_mcp_server("job", __version__, [get_job_state, finish_filing])


def _says(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}
