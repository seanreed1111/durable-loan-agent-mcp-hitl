"""The job API in a process of its own, so that a test can kill it.

python -m tests.integration.api_process '{"settings": {...}}'
"""

import asyncio
import json
import sys

from loan_desk.api.app import serve_api
from loan_desk.logs import configure_logging
from loan_desk.settings import Settings


async def serve(settings: Settings) -> None:
    async with serve_api(settings) as url:
        print(f"Listening on {url}", flush=True)
        await asyncio.Event().wait()


if __name__ == "__main__":
    configure_logging()
    asyncio.run(serve(Settings.model_validate(json.loads(sys.argv[1])["settings"])))
