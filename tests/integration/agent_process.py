"""An agent run in a process of its own, so that a test can choose its environment or kill it.

python -m tests.integration.agent_process '{"api": ..., "filings": ..., "loan_book": ..., ...}'
"""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from claude_agent_sdk.types import SessionKey, SessionStoreEntry
from pydantic import SecretStr

from loan_desk.agent.options import ServerUrls
from tests.integration.agent_support import options_for, run
from tests.support import ALICE
from tests.support.tokens import tokens_of


class FileSessionStore:
    """The SDK's session store as a file with one entry a line. Good enough for one session."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        with self._path.open("a") as file:
            file.writelines(json.dumps(entry) + "\n" for entry in entries)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        if not self._path.exists():
            return None
        return [json.loads(line) for line in self._path.read_text().splitlines()]


async def main(arguments: dict[str, str]) -> None:
    folder = Path(arguments["folder"])
    options = options_for(
        arguments["api"],
        ServerUrls(filings=arguments["filings"], loan_book=arguments["loan_book"]),
        folder,
        job_id=UUID(arguments["job_id"]),
        tokens={
            server: replace(token, value=SecretStr(arguments[f"{server}_token"]))
            for server, token in tokens_of(ALICE).items()
        },
        session_id=arguments["session_id"],
        session_store=FileSessionStore(folder / "session.jsonl"),
        session_store_flush="eager",
    )
    await run(options, arguments["prompt"])


if __name__ == "__main__":
    asyncio.run(main(json.loads(sys.argv[1])))
