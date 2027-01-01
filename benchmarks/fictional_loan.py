"""The loan that the kill benchmark works on, and what its amendments really change.

Both come from github.com/seanreed1111/rag-source-datasets, at one commit. The scripted agent has a
script of its own in ``loans/``. So whether a job ended right is judged by answers that the agent
never sees.
"""

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter

from loan_desk.agent.scripted import Script, read_script
from loan_desk.loan_file import LoanFile, read_loan_file
from loan_desk.loanbook.models import ChangeSet
from loan_desk.loanbook.values import TermValue

ROOT = Path(__file__).parents[1]
# The commit that AGENTS.md names as well. Move both together.
DATA_COMMIT = "e2e873b1e5114467a37bc3591704cf051b48a29c"
DATA_REPO = "https://github.com/seanreed1111/rag-source-datasets"
DATASET = "fictional-term-loan"
DATA = ROOT / "data" / "rag"
LOAN_FILE = ROOT / "loans" / "fictional-term-loan.toml"
SCRIPT_FILE = ROOT / "loans" / "fictional-term-loan-agent-script.toml"
LOAN_ID = "fictional-term-loan"
FETCH = "uv run python -m benchmarks.kill_benchmark fetch-loan"


class LoanNotFetched(Exception):
    """The filings aren't there, or they are from another commit."""


class Change(BaseModel):
    """One changed term, as a case of the dataset has it."""

    model_config = ConfigDict(frozen=True)

    facility_id: str
    term_key: str
    before: TermValue | None
    after: TermValue
    effective_from: str | None
    source: str
    quote: str


class NewFacility(BaseModel):
    model_config = ConfigDict(frozen=True)

    facility_id: str
    name: str
    quote: str


class Answer(BaseModel):
    """What one filing changes."""

    model_config = ConfigDict(frozen=True)

    changes: tuple[Change, ...]
    new_facilities: tuple[NewFacility, ...]


def fetch_loan() -> None:
    """Get the dataset at the commit above, with its own tool, which checks every file."""
    tool = f"git+{DATA_REPO}@{DATA_COMMIT}"
    subprocess.run(
        ["uvx", "--from", tool, "rag-data", "fetch", DATASET, "--to", str(DATA)],
        check=True,
        cwd=ROOT,
    )


def read_loan() -> LoanFile:
    check_is_fetched()
    return read_loan_file(LOAN_FILE)


def read_loan_script() -> Script:
    return read_script(SCRIPT_FILE)


def check_is_fetched() -> None:
    record = DATA / "rag-data.json"
    found = json.loads(record.read_text())["datasets"] if record.exists() else {}
    commit = found.get(DATASET, {}).get("commit")
    if commit != DATA_COMMIT:
        problem = f"is from commit {commit}, not {DATA_COMMIT}" if commit else "isn't here yet"
        raise LoanNotFetched(f"The invented loan {problem}. Run: {FETCH}")


def read_answers(loan: LoanFile) -> Mapping[str, Answer]:
    """By filing. Every filing has one."""
    by_path = {f"raw/{filing.path.name}": filing.document_id for filing in loan.filings}
    lines = (DATA / DATASET / "eval_cases.jsonl").read_text("utf-8").splitlines()
    cases = [json.loads(line) for line in lines]
    answers = {
        by_path[case["context"]["filing"]]: TypeAdapter(Answer).validate_python(
            case["expected_answer"]
        )
        for case in cases
    }
    if missing := set(by_path.values()) - answers.keys():
        raise LoanNotFetched(f"The dataset has no answer for {', '.join(sorted(missing))}.")
    return answers


def what_is_wrong(change_sets: Sequence[ChangeSet], answers: Mapping[str, Answer]) -> Sequence[str]:
    """How a job's proposals differ from the answers. Nothing, if they are exactly the same.

    Only values and dates are compared, and where they come from. Ids, times and the agent's
    reasons differ or don't matter.
    """
    problems: list[str] = []
    live = [s for s in change_sets if s.status != "withdrawn"]
    for document_id, answer in answers.items():
        found = [s for s in live if s.document_id == document_id]
        if len(found) != 1:
            problems.append(f"{document_id} has {len(found)} proposals and not one")
            continue
        (change_set,) = found
        status = "pending" if answer.changes else "no_changes"
        if change_set.status != status:
            problems.append(f"{document_id} is {change_set.status} and not {status}")
        if _proposed(change_set) != _wanted(answer):
            problems.append(f"{document_id} has other changes than the answer")
        if stale := [line.term_key for line in change_set.lines if line.status != "pending"]:
            problems.append(f"{document_id} has lines that can't be approved: {', '.join(stale)}")
    if extra := {s.document_id for s in live} - answers.keys():
        problems.append(f"there are proposals for other filings: {', '.join(sorted(extra))}")
    return problems


def duplicates(change_sets: Sequence[ChangeSet]) -> Sequence[str]:
    """What is there twice: a proposal for a filing, or a term in a proposal."""
    live = [s for s in change_sets if s.status != "withdrawn"]
    filings = [s.document_id for s in live]
    terms = [(s.document_id, line.facility_id, line.term_key) for s in live for line in s.lines]
    facilities = [f.facility_id for s in live for f in s.facilities]
    return [
        *sorted({f"two proposals for {name}" for name in filings if filings.count(name) > 1}),
        *sorted({f"{'/'.join(term)} twice" for term in terms if terms.count(term) > 1}),
        *sorted({f"facility {f} twice" for f in facilities if facilities.count(f) > 1}),
    ]


def _proposed(change_set: ChangeSet) -> tuple[Sequence[object], Sequence[object]]:
    lines = [
        (
            line.facility_id,
            line.term_key,
            line.old_value,
            line.new_value,
            str(line.effective_from) if line.effective_from else None,
            line.source_section,
            line.source_quote,
        )
        for line in change_set.lines
    ]
    facilities = [(f.facility_id, f.name, f.source_quote) for f in change_set.facilities]
    return sorted(lines, key=str), sorted(facilities)


def _wanted(answer: Answer) -> tuple[Sequence[object], Sequence[object]]:
    lines = [
        (
            change.facility_id,
            change.term_key,
            change.before,
            change.after,
            change.effective_from,
            change.source.partition("#")[2],
            change.quote,
        )
        for change in answer.changes
    ]
    facilities = [(f.facility_id, f.name, f.quote) for f in answer.new_facilities]
    return sorted(lines, key=str), sorted(facilities)
