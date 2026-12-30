"""A worker in a process of its own, so that a test can kill it.

python -m tests.integration.worker_process '{"model_url": ..., "settings": {...}}'

It is `desk worker` with one difference: the scripted model runs in the test's own process. So the
test sees every request, and the model outlives the worker, as a real one would.
"""

import asyncio
import json
import sys

from loan_desk.agent.options import ModelConnection
from loan_desk.cli import run_worker
from loan_desk.logs import configure_logging
from loan_desk.settings import Settings
from tests.integration.agent_support import FAKE_KEY

if __name__ == "__main__":
    arguments = json.loads(sys.argv[1])
    configure_logging()
    asyncio.run(
        run_worker(
            Settings.model_validate(arguments["settings"]),
            ModelConnection(base_url=arguments["model_url"], api_key=FAKE_KEY),
        )
    )
