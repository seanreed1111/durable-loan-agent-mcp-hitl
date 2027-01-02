"""The numbers of kill-benchmark-protocol.md. They were fixed before the first counted run.

``tests/unit/test_kill_benchmark_protocol.py`` holds this file against that one.
"""

import hashlib
from pathlib import Path

PROTOCOL = Path(__file__).with_name("kill-benchmark-protocol.md")

CLEAN_RUN = 112  # model requests of a job that no kill interrupts, in both arms
BUDGET = 2 * CLEAN_RUN
EXPECTED_KILLS = (0.5, 1.0, 2.0, 4.0)  # in a clean run, on average
SEEDS = range(1, 101)
TRIAL_SEEDS = range(10_001, 10_101)  # for trying the benchmark out. These never count
CONFIDENCE_OF_INTERVALS = 0.95
FIT_IS_REJECTED_BELOW = 0.01  # the test at the 99% level


def protocol_sha256() -> str:
    return hashlib.sha256(PROTOCOL.read_bytes()).hexdigest()
