"""The tiny loan with filings so long that no conversation holds them, for the tests."""

import datetime as dt
from pathlib import Path

from loan_desk.agent.scripted import Script, ScriptedFiling, ScriptedLine, read_script
from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.values import AmountWithTestValue
from tests.support import TINY_LOAN_SCRIPT, tiny_loan

LONG = "long-loan"
# More sections than the agent can read in one conversation are in the first filing alone.
SECTIONS = {"credit-agreement": 28, "amendment-1": 28, "amendment-2": 14}
FIRST = 101  # no section of the tiny loan has such a number
_PARAGRAPH = (
    "<p>({n}) Invented words of section {section}, which change no term of the loan. "
    + "The parties have read this paragraph and agree that it says nothing of use. " * 9
    + "</p>\n"
)


def long_loan(folder: Path) -> tuple[LoanFile, Script]:
    """What the tiny loan says, and the same changes, with a lot around them that says nothing.
    Each added section is about 3,000 tokens, and there are about 210,000 in all."""
    tiny = tiny_loan()
    filings = []
    for filing in tiny.filings:
        added = "".join(
            f'<h2 id="{number}">Section {number}. More of the same</h2>\n'
            + "".join(_PARAGRAPH.format(n=n, section=number) for n in range(1, 16))
            for number in _numbers(filing.document_id)
        )
        path = folder / filing.path.name
        path.write_text(filing.path.read_text().replace("</body>", f"{added}</body>"))
        filings.append(filing.model_copy(update={"path": path}))
    loan = tiny.loan.model_copy(update={"loan_id": LONG})
    script = read_script(TINY_LOAN_SCRIPT)
    return tiny.model_copy(update={"loan": loan, "filings": tuple(filings)}), Script(
        filings=tuple(
            f.model_copy(update={"reads": tuple(str(n) for n in _numbers(f.document_id))})
            for f in script.filings
        )
    )


def _numbers(document_id: str) -> range:
    return range(FIRST, FIRST + SECTIONS[document_id])


WORDY = "wordy-loan"
QUIET = "150"  # the section of the first amendment that changes a term without naming it
QUIET_CHANGE = (
    "From March 14, 2025, the Borrower will have at least $4,000,000 of cash on the last day of "
    "each fiscal quarter."
)


def wordy_loan(folder: Path) -> tuple[LoanFile, Script]:
    """What the tiny loan says, with a few sections around it that say nothing, and with a change in
    words that the program's flags don't know. With DESK_SCREEN_MIN_TOKENS at 600, the first two
    filings are long, and the third is short."""
    tiny = tiny_loan()
    filings = []
    for filing, numbers in zip(tiny.filings, (range(101, 105), range(201, 205), ()), strict=True):
        added = "".join(
            f'<h2 id="{number}">Section {number}. More of the same</h2>\n'
            + _PARAGRAPH.format(n=1, section=number)
            for number in numbers
        )
        if filing.document_id == "amendment-1":
            added += f'<h2 id="{QUIET}">Section {QUIET}. Cash</h2>\n<p>{QUIET_CHANGE}</p>\n'
        path = folder / filing.path.name
        path.write_text(filing.path.read_text().replace("</body>", f"{added}</body>"))
        filings.append(filing.model_copy(update={"path": path}))
    loan = tiny.loan.model_copy(update={"loan_id": WORDY})
    return tiny.model_copy(update={"loan": loan, "filings": tuple(filings)}), Script(
        filings=tuple(_with_the_quiet_change(f) for f in read_script(TINY_LOAN_SCRIPT).filings)
    )


def _with_the_quiet_change(filing: ScriptedFiling) -> ScriptedFiling:
    if filing.document_id != "amendment-1":
        return filing
    line = ScriptedLine(
        facility_id="all",
        term_key="minimum_liquidity",
        new_value=AmountWithTestValue.model_validate(
            {"amount": "4000000", "test": "on the last day of each fiscal quarter"}
        ),
        effective_from=dt.date(2025, 3, 14),
        source_section=QUIET,
        source_quote=QUIET_CHANGE,
        agent_reason="The cash that the Borrower has to keep is its liquidity.",
    )
    return filing.model_copy(update={"lines": (*filing.lines, line)})
