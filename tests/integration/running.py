"""A program of the desk in a process of its own, which a test can read and kill."""

import asyncio
import contextlib
import json
import sys
from asyncio.subprocess import PIPE, STDOUT, Process
from typing import Any

from tests.support import ROOT


async def start_module(name: str, arguments: dict[str, Any]) -> "Running":
    """``python -m tests.integration.NAME``, with the arguments as JSON."""
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", f"tests.integration.{name}", json.dumps(arguments)),
        cwd=ROOT,
        stdout=PIPE,
        stderr=STDOUT,
    )
    return Running(process)


class Running:
    """One process, and what it has said so far."""

    def __init__(self, process: Process) -> None:
        self.process = process
        self.log: list[str] = []
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.process.stdout is not None
        async for line in self.process.stdout:
            self.log.append(line.decode())

    def has_said(self, words: str) -> bool:
        return any(words in line for line in self.log)

    async def until_it_says(self, words: str, seconds: float = 60) -> None:
        async with asyncio.timeout(seconds):
            while not self.has_said(words):  # noqa: ASYNC110
                await asyncio.sleep(0.02)

    async def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()
        await self.process.wait()
        await self._reading
