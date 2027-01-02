"""A worker for the kill benchmark, in a process of its own so that it can be killed.

python -m benchmarks.worker_process '{"model_url": ..., "temporary_folder": ..., "settings": {...}}'

It is `desk worker`, with one difference: the scripted model runs in the benchmark's process, so it
outlives the worker, as a real one would.
"""

import asyncio
import json
import sys
import tempfile

from loan_desk.agent.options import ModelConnection
from loan_desk.cli import run_worker
from loan_desk.logs import configure_logging
from loan_desk.settings import Settings

if __name__ == "__main__":
    arguments = json.loads(sys.argv[1])
    # A killed worker can't clean up. Here the benchmark does it, with the rest of the job's folder.
    tempfile.tempdir = arguments["temporary_folder"]
    configure_logging()
    asyncio.run(
        run_worker(
            Settings.model_validate(arguments["settings"]),
            ModelConnection(
                base_url=arguments["model_url"], api_key="sk-ant-FAKEFAKEFAKE-scripted-model"
            ),
        )
    )
