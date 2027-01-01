"""The tiny loan with filings so long that no conversation holds them, for the tests."""

from pathlib import Path

from loan_desk.agent.scripted import Script, read_script
from loan_desk.loan_file import LoanFile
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
