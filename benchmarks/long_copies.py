"""The invented loan with two long full copies of its agreement added, for the check of model
routing.

The dataset has thirteen short filings, and the kill benchmark counts every model request on them.
So nothing is added there. These two are written here, by a program, and belong to a loan with a
name of its own:

- ``conformed-copy`` is the agreement as its amendments have left it, for convenience. It changes
  nothing.
- ``restated-agreement`` replaces it. Almost everything is the same, and four terms change. One of
  them is in a new section, and in words that don't name the term.

What is around the terms says nothing about them. The author of these copies also wrote the flags
and the script, so this shows that the parts work together, and not how good a model reads.
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchmarks.fictional_loan import Answer, Change, read_answers, read_loan, read_loan_script
from loan_desk.agent.scripted import Script, ScriptedFiling, ScriptedLine
from loan_desk.loan_file import FilingFile, LoanFile
from loan_desk.loanbook.values import (
    AmountWithTestValue,
    BusinessDaysValue,
    MaturityValue,
    NamesValue,
    TermValue,
)

LOAN_ID = "fictional-term-loan-with-long-copies"
CONFORMED, RESTATED = "conformed-copy", "restated-agreement"
NEW_PARTY_SECTION = "9.2"

_BORROWER, _LENDER = "GRANITE FINCH LOGISTICS, INC.", "EXAMPLE LENDING COMPANY, LLC"
_TOPICS = (
    "Books and Records", "Insurance of the Warehouses", "Compliance with Laws", "Payment of Taxes",
    "Use of Vehicles", "Care of Property", "Permits and Licenses", "Environmental Matters",
    "Employee Benefit Plans", "Inspection Visits", "Further Assurances", "Dealings with Owners",
    "Limits on Liens", "Limits on Other Debt", "Limits on Dividends", "Sale of Assets",
    "Mergers and Consolidation", "Nature of Business", "Fiscal Year", "Sanctions",
    "Notices", "Waivers and Consents", "Successors and Assigns", "Costs and Expenses",
    "Indemnity", "Counterparts", "Headings", "Severability",
    "Governing Law", "Courts", "Jury Trial", "Confidentiality",
)  # fmt: skip
_PARAGRAPHS = (
    "The Borrower will see to it that what this Section {number} says about {topic} is done by "
    "each of its Subsidiaries as well, in good order and with the care that a sensible company of "
    "its size in the same line of work would take.",
    "Nothing in this Section {number} keeps the Borrower from acting in the ordinary course of its "
    "business, so long as no Default has happened and is going on, and so long as the Lender has "
    "been told in writing of anything out of the ordinary within a sensible time.",
    "If the Lender asks for it, the Borrower will hand over copies of whatever papers it has about "
    "{topic}, and will let people whom the Lender sends look at them in its offices during working "
    "hours, after a notice that gives it enough time to prepare.",
    "The parties have talked about {topic} at length. They agree that the words of this Section "
    "{number} say all that they meant, and that no letter, draft or talk from before the date of "
    "this Agreement adds anything to them or takes anything away.",
)


def read_loan_with_long_copies(folder: Path) -> LoanFile:
    """Writes the two copies into the folder. The thirteen filings stay where they are."""
    loan = read_loan()
    added = [
        _filing(folder, CONFORMED, "Conformed Copy of the Credit Agreement", dt.date(2026, 10, 15)),
        _filing(folder, RESTATED, "Restated Credit Agreement", dt.date(2026, 12, 15)),
    ]
    return loan.model_copy(
        update={
            "loan": loan.loan.model_copy(update={"loan_id": LOAN_ID}),
            "filings": (*loan.filings, *added),
        }
    )


def _filing(folder: Path, document_id: str, title: str, dated: dt.date) -> FilingFile:
    path = folder / f"{dated}-{document_id}.htm"
    path.write_text(_html(document_id, title, dated), "utf-8")
    return FilingFile(document_id=document_id, title=title, dated=dated, path=path)


def _html(document_id: str, title: str, dated: dt.date) -> str:
    is_new = document_id == RESTATED
    parts = [
        f"<h1>{title.upper()}</h1>",
        f"<p>dated as of {_day(dated)}, among {_BORROWER}, {_LENDER} and WILLOW SAMPLE TRUST "
        "COMPANY.</p>",
    ]
    for number, heading, paragraphs in _sections(is_new=is_new):
        parts.append(f'<h2 id="{number}">Section {number} {heading}</h2>')
        parts += [f"<p>{paragraph}</p>" for paragraph in paragraphs]
    body = "\n".join(parts)
    return (
        "<!DOCTYPE html>\n"
        "<!-- Invented for tests and demos. Not a real company, lender, agent or loan. -->\n"
        f'<html lang="en">\n<head><meta charset="utf-8"><title>{title}</title></head>\n'
        f"<body>\n{body}\n</body>\n</html>\n"
    )


def _sections(*, is_new: bool) -> Sequence[tuple[str, str, Sequence[str]]]:
    with_terms = [
        ("1.1", "Defined Terms", [
            '"Applicable Margin" means (i) for the Term Loan, 6.50% per annum for Term SOFR Loans, '
            "and (ii) for the Delayed Draw Term Loan, 7.10% per annum for Term SOFR Loans.",
            '"Liquidity" means, on any date, the unrestricted cash of the Borrower and its '
            "Subsidiaries.",
            '"Maturity Date" means, for the Term Loan, September 30, 2029.',
            DELAYED_DRAW_MATURITY if is_new else
            '"Maturity Date" means, for the Delayed Draw Term Loan, March 15, 2028.',
        ]),
        ("2.1", "The Loans", [
            "The Lender has made the Term Loan and the Delayed Draw Term Loan. The Borrower will "
            "repay each of them on its Maturity Date.",
        ]),
        ("2.6", "Prepayment Premium", [
            "No premium is due for a prepayment of the Term Loan after February 27, 2026.",
        ]),
        ("5.1", "Monthly Reports", [
            REPORTS if is_new else
            "The Borrower will deliver to the Administrative Agent a monthly report within 10 "
            "Business Days after the end of each month.",
        ]),
        ("6.2", "Minimum Liquidity", [
            LIQUIDITY if is_new else
            "The Borrower will not permit Liquidity, as of the last day of any calendar month, to "
            "be less than $7,500,000, or $5,000,000 once the Lender has confirmed the new equity.",
        ]),
        ("9.1", "Appointment of the Administrative Agent", [
            "Willow Sample Trust Company has been the Administrative Agent since June 14, 2024.",
        ]),
    ]  # fmt: skip
    if is_new:
        with_terms.append((NEW_PARTY_SECTION, "A New Party", [NEW_PARTY]))
    around = [
        (
            f"{10 + i // 8}.{i % 8 + 1}",
            topic,
            [text.format(number=f"{10 + i // 8}.{i % 8 + 1}", topic=topic) for text in _PARAGRAPHS],
        )
        for i, topic in enumerate(_TOPICS)
    ]
    return [*with_terms, *around]


DELAYED_DRAW_MATURITY = (
    'From December 15, 2026, "Maturity Date" means, for the Delayed Draw Term Loan, September 30, '
    "2029."
)
REPORTS = (
    "From January 1, 2027, the Borrower will deliver to the Administrative Agent a monthly report "
    "within 8 Business Days after the end of each month."
)
LIQUIDITY = (
    "From December 15, 2026, the Borrower will not permit Liquidity, as of the last day of any "
    "calendar month, to be less than $9,000,000."
)
NEW_PARTY = (
    "From December 15, 2026, Larkspur Invented Trust LLC takes the place of Willow Sample Trust "
    "Company and does all that this Agreement asks of it."
)
# What was there before is the newest proposal for the term. That can be one that waits for
# a condition, such as the tenth amendment's lower liquidity.
_BEFORE_AND_AFTER: Sequence[
    tuple[str, str, TermValue, TermValue, dt.date, str, str, str]
] = (
    (
        "delayed-draw", "maturity_date",
        MaturityValue(date=dt.date(2028, 3, 15)), MaturityValue(date=dt.date(2029, 9, 30)),
        dt.date(2026, 12, 15), "1.1", DELAYED_DRAW_MATURITY,
        "The second loan now matures together with the first.",
    ),
    (
        "all", "monthly_report_deadline",
        BusinessDaysValue(days=10), BusinessDaysValue(days=8),
        dt.date(2027, 1, 1), "5.1", REPORTS,
        "The Borrower has two days less for each report.",
    ),
    (
        "all", "minimum_liquidity",
        AmountWithTestValue.model_validate(
            {"amount": "5000000", "test": "on the last day of each calendar month"}
        ),
        AmountWithTestValue.model_validate(
            {"amount": "9000000", "test": "on the last day of each calendar month"}
        ),
        dt.date(2026, 12, 15), "6.2", LIQUIDITY,
        "The covenant is tighter, and no longer steps down.",
    ),
    (
        "all", "administrative_agent",
        NamesValue(names=("Willow Sample Trust Company",)),
        NamesValue(names=("Larkspur Invented Trust LLC",)),
        dt.date(2026, 12, 15), NEW_PARTY_SECTION, NEW_PARTY,
        "A new party takes over from the agent.",
    ),
)  # fmt: skip


def script_with_long_copies() -> Script:
    """What the scripted model finds in all fifteen filings, if it is sent the text."""
    lines = tuple(
        ScriptedLine(
            facility_id=facility_id,
            term_key=term_key,
            new_value=after,
            effective_from=starts,
            source_section=section_id,
            source_quote=quote,
            agent_reason=reason,
        )
        for facility_id, term_key, _, after, starts, section_id, quote, reason in _BEFORE_AND_AFTER
    )
    return Script(
        filings=(
            *read_loan_script().filings,
            ScriptedFiling(document_id=CONFORMED),
            ScriptedFiling(document_id=RESTATED, lines=lines),
        )
    )


def answers_with_long_copies() -> Mapping[str, Answer]:
    """The dataset's own answers, and those for the two copies."""
    changes = tuple(
        Change(
            facility_id=facility_id,
            term_key=term_key,
            before=before,
            after=after,
            effective_from=str(starts),
            source=f"{RESTATED}#{section_id}",
            quote=quote,
        )
        for facility_id, term_key, before, after, starts, section_id, quote, _ in _BEFORE_AND_AFTER
    )
    return {
        **read_answers(read_loan()),
        CONFORMED: Answer(changes=(), new_facilities=()),
        RESTATED: Answer(changes=changes, new_facilities=()),
    }


def _day(day: dt.date) -> str:
    return f"{day:%B} {day.day}, {day.year}"
