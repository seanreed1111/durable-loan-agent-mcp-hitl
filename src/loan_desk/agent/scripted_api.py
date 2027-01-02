"""A scripted stand-in for the Claude API, on this computer. It costs nothing.

The Claude Code CLI that ships inside the Agent SDK is started for real and pointed here with
``ANTHROPIC_BASE_URL``. So the agent loop, the MCP connections and the permission checks are all
real. Only the model's decisions are scripted: a function from the request to a list of content
blocks, or to an HTTP error.

Copied from github.com/seanreed1111/claude-agent-sdk-walkthrough at
204f974671c9bee318a2870b378cc8cc99e499eb, posts/07-record-and-replay/tests/scripted_api.py.
Changed: the input tokens follow the size of the request, because the CLI goes by them when it
decides to compact, and a test can give other numbers, an error can say what went wrong and isn't
tried again, ids differ between two of these, as those of two real replies do, a CLI that is killed
leaves no error in the output, and thinking blocks are left out.
"""

import contextlib
import json
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import MappingProxyType
from typing import Any, Self
from uuid import uuid4

Block = dict[str, Any]
Request = dict[str, Any]
CHARACTERS_PER_TOKEN = 4


@dataclass(frozen=True)
class ApiError:
    status: int
    kind: str = "invalid_request_error"
    message: str = "scripted error"


Model = Callable[[Request], list[Block] | ApiError]
CountTokens = Callable[[Request, list[Block]], int]  # of a request, when this is the answer to it


def count_tokens(request: Request, _: list[Block]) -> int:
    return len(json.dumps(request)) // CHARACTERS_PER_TOKEN


def say(text: str) -> Block:
    return {"type": "text", "text": text}


def call(name: str, **tool_input: Any) -> Block:
    return {"type": "tool_use", "name": name, "input": tool_input}


def _events(
    turn: list[Block], number: str, request: Request, input_tokens: int
) -> Iterable[dict[str, Any]]:
    """One streamed Messages API reply holding the scripted blocks."""
    message: dict[str, Any] = {
        "id": f"msg_{number}",
        "type": "message",
        "role": "assistant",
        "model": request["model"],
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": 1},
    }
    yield {"type": "message_start", "message": message}
    for i, block in enumerate(turn):
        if block["type"] == "text":
            start, delta = say(""), {"type": "text_delta", "text": block["text"]}
        else:
            start = {**block, "id": f"toolu_{number}_{i}", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        yield {"type": "content_block_start", "index": i, "content_block": start}
        yield {"type": "content_block_delta", "index": i, "delta": delta}
        yield {"type": "content_block_stop", "index": i}
    stop = "tool_use" if any(block["type"] == "tool_use" for block in turn) else "end_turn"
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": stop, "stop_sequence": None},
        "usage": {"output_tokens": sum(len(json.dumps(b)) for b in turn) // CHARACTERS_PER_TOKEN},
    }
    yield {"type": "message_stop"}


class _Server(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), ConnectionError):  # the CLI was killed between requests
            super().handle_error(request, client_address)


class ScriptedApi:
    """Answers each ``POST /v1/messages`` with what the model function returns."""

    def __init__(self, model: Model, tokens: CountTokens = count_tokens) -> None:
        self.requests: list[Request] = []
        self.headers: list[dict[str, str]] = []  # by lower-case name, one for each request
        self._lock = threading.Lock()
        self._id = uuid4().hex[:8]
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.path.partition("?")[0] != "/v1/messages":
                    self.send_error(404)
                    return
                with api._lock:
                    api.requests.append(body)
                    api.headers.append({k.lower(): v for k, v in self.headers.items()})
                    number = f"{api._id}_{len(api.requests)}"
                turn = model(body)
                if isinstance(turn, ApiError):
                    error = {"type": turn.kind, "message": turn.message}
                    payload = json.dumps({"type": "error", "error": error}).encode()
                    # Or the CLI would try some of them again for minutes.
                    self._send(
                        turn.status, "application/json", payload, {"x-should-retry": "false"}
                    )
                    return
                payload = "".join(
                    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                    for event in _events(turn, number, body, tokens(body, turn))
                ).encode()
                self._send(200, "text/event-stream", payload)

            def _send(
                self,
                status: int,
                content_type: str,
                payload: bytes,
                headers: Mapping[str, str] = MappingProxyType({}),
            ) -> None:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("content-type", content_type)
                self.send_header("content-length", str(len(payload)))
                with contextlib.suppress(ConnectionError):  # the CLI was stopped in the meantime
                    self.end_headers()
                    self.wfile.write(payload)

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
