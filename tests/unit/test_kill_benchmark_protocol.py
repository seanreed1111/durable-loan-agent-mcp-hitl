"""The protocol is a text for people, and the program has its numbers. They have to agree."""

from benchmarks import protocol
from benchmarks.fictional_loan import DATA_COMMIT
from benchmarks.figures import expected_without_checkpoints
from benchmarks.one_job import STALLED_AFTER_SECONDS
from tests.support import ROOT

TEXT = protocol.PROTOCOL.read_text("utf-8")


def test_the_protocol_says_what_the_program_does() -> None:
    assert f"**{protocol.CLEAN_RUN} model requests**" in TEXT
    assert f"**{protocol.BUDGET} model requests**" in TEXT
    assert "**0.5, 1, 2 and 4 expected kills**" in TEXT
    assert protocol.EXPECTED_KILLS == (0.5, 1, 2, 4)
    assert "100 seeds, 1 to 100," in TEXT
    assert (protocol.SEEDS[0], protocol.SEEDS[-1]) == (1, 100)
    assert "The seeds from 10,001 on" in TEXT
    assert protocol.TRIAL_SEEDS[0] == 10_001
    assert f"after {STALLED_AFTER_SECONDS} seconds of silence" in TEXT


def test_the_protocol_has_the_right_chances() -> None:
    chances = [
        f"{expected_without_checkpoints(rate, protocol.CLEAN_RUN):.1%}"
        for rate in protocol.EXPECTED_KILLS
    ]
    assert f"{', '.join(chances[:-1])} and {chances[-1]}" in TEXT


def test_the_data_is_pinned_to_one_commit() -> None:
    """AGENTS.md names it for people and agents, and the benchmark fetches by it."""
    assert f"rag-source-datasets@{DATA_COMMIT}" in (ROOT / "AGENTS.md").read_text("utf-8")
