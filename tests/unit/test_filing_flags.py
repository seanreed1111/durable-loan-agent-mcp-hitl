"""What the program itself can tell about the sections of a filing."""

from collections.abc import Sequence

import pytest

from loan_desk.filings.redlines import Run
from loan_desk.filings.signals import flag
from loan_desk.ports import FilingFlags, Flag, Section
from tests.support import tiny_loan

TERMS = tiny_loan().terms


def section(section_id: str, text: str, *more: Run) -> Section:
    return Section(
        section_id=section_id,
        heading=f"Section {section_id}",
        blocks=((Run(text=text, mark="plain"), *more),),
    )


AGREEMENT = [
    section("1.1", "Maturity Date means January 16, 2027."),
    section("2.1", "The Lender makes a loan."),
    section("6.1", "Liquidity may not be less than $5,000,000."),
    section("9.1", "Books and records."),
    section("9.2", "Insurance."),
]


def flags(sections: Sequence[Section], *earlier: Sequence[Section]) -> dict[str, tuple[Flag, ...]]:
    return {s.section_id: s.flags for s in _flag(sections, *earlier).sections}


def _flag(sections: Sequence[Section], *earlier: Sequence[Section]) -> FilingFlags:
    return flag(sections, [(f"filing-{n}", s) for n, s in enumerate(earlier, start=1)], TERMS)


def test_a_first_filing_has_only_its_words_to_go_by() -> None:
    assert flags(AGREEMENT) == {
        "1.1": ("term_words",),
        "2.1": (),
        "6.1": ("term_words",),
        "9.1": (),
        "9.2": (),
    }
    assert _flag(AGREEMENT).compared_with is None


@pytest.mark.parametrize(
    "text",
    [
        "the Initial Term Loan matures on June 30, 2029",
        "its final MATURITY",
        "unless the loan has ma\u00adtured",  # a soft hyphen, which a page can hide in a word
        "the margins, and interest",
        "interest at a mar-gin",
        "minimum liquidity",
        "is no longer liquid",
    ],
)
def test_other_forms_of_a_terms_words_count(text: str) -> None:
    assert flags([section("1", text)]) == {"1": ("term_words",)}


@pytest.mark.parametrize("text", ["interest is due", "the minimum amount", "a date", "the rate"])
def test_a_word_that_says_little_isnt_enough(text: str) -> None:
    assert flags([section("1", text)]) == {"1": ()}


@pytest.mark.parametrize("mark", ["deleted", "inserted"])
def test_a_marked_word_is_a_redline_and_is_read_too(mark: str) -> None:
    marked = Run.model_validate({"text": " at maturity", "mark": mark})
    assert flags([section("1", "All is due", marked)]) == {"1": ("redline", "term_words")}


def test_a_full_copy_is_compared_with_the_one_before_it() -> None:
    copy = [
        *AGREEMENT[:3],
        section("9.1", "Books and records, and a new lender."),
        section("9.3", "A new party does what the old one did."),
    ]
    found = _flag(copy, AGREEMENT)
    assert found.compared_with == "filing-1"
    assert {s.section_id: s.flags for s in found.sections} == {
        "1.1": ("term_words",),
        "2.1": (),
        "6.1": ("term_words",),
        "9.1": ("differs",),
        "9.3": ("differs",),
    }
    assert found.gone == ("9.2",)


def test_a_copy_in_an_exhibit_is_found_by_its_own_numbers() -> None:
    exhibit = [s.model_copy(update={"section_id": f"exhibit-a/{s.section_id}"}) for s in AGREEMENT]
    amendment = [section("1", "The agreement is amended as in Exhibit A."), *exhibit]
    found = flags(amendment, AGREEMENT)
    assert found["exhibit-a/9.1"] == ()
    assert found["1"] == ("differs",)


def test_a_new_copy_that_leaves_an_amendment_out_again_shows() -> None:
    """It says the same as the old copy. So only the amendment in between tells that the value
    changes back."""
    amendment = [section("1", "Section 9.2 is amended to read: more insurance.")]
    assert flags(AGREEMENT, AGREEMENT, amendment)["9.2"] == ("amended_since",)
    assert flags(AGREEMENT, AGREEMENT, amendment)["9.1"] == ()
    of_all_of_it = [section("1", "Section 9 is amended, and so is Section 12.1.")]
    assert flags(AGREEMENT, AGREEMENT, of_all_of_it)["9.1"] == ("amended_since",)
    by_article = [section("1", "Article IX is amended.")]
    assert flags(AGREEMENT, AGREEMENT, by_article)["9.1"] == ("amended_since",)


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("Sections 6, 7 and 8 are amended.", "6.1 7.1 7.2 8.1"),
        ("Sections 6 to 8 are amended.", "6.1 7.1 7.2 8.1"),
        ("Articles VI and VII are amended.", "6.1 7.1 7.2"),
        ("Articles VI through VIII are amended.", "6.1 7.1 7.2 8.1"),
        ("Sections 6.1(a)(ii) through 7.1 are deleted.", "6.1 7.1"),
        ("Section 5.9 - Section 7.1", "6.1 7.1"),
        ("See \u00a7 7.", "7.1 7.2"),
        ("Clause 7.2, and Section 8.1(b)", "7.2 8.1"),
        ("Annex II is replaced.", "annex-ii annex-ii/1"),
        ("Section six point one is amended.", "6.1"),
        ("Article Seven is deleted, and so is Section Eight.", "7.1 7.2 8.1"),
        ("Sections six to eight are amended.", "6.1 7.1 7.2 8.1"),
        ("Section Twenty-Seven is amended, and Section seventeen.", ""),
        ("Section 7.10 is amended, as is Section 78.", ""),
        ("The parties met on page 7.", ""),
    ],
)
def test_an_amendment_can_name_sections_in_many_ways(text: str, named: str) -> None:
    ids = ("6.1", "7.1", "7.2", "8.1", "annex-ii", "annex-ii/1")
    copy = [section(section_id, f"Words of {section_id}.") for section_id in ids]
    found = flags(copy, copy, [section("2", text)])
    assert " ".join(i for i, why in found.items() if why) == named


def headed(section_id: str, heading: str, text: str) -> Section:
    return section(section_id, text).model_copy(update={"heading": heading})


CASH = "The Borrower must keep $5,000,000 of cash on hand at each month end."
WORDED = [
    headed("1.1", "Section 1.1 Defined Terms", '"Cash Sweep" means a payment out of spare money.'),
    headed("6.3", "Section 6.3 Cash on Hand", CASH),
    headed("6.4", "Section 6.4 Debt", "Debt stays below 3.50 to 1.00 of EBITDA."),
    headed("6.5", "Section 6.5 Fees", "A fee of 2.5% falls due on March 31, 2027."),
    headed("7.1", "Section 7.1 Inspection of the Warehouses", "The Lender may look at them."),
    headed("annex-i", "Annex I", "The offices of the parties."),
    headed("annex-v", "ANNEX V", "The form of a notice."),
]


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("The cash on hand covenant is amended by replacing $5,000,000 with $8,000,000.", "6.3"),
        ("The covenant on cash that it has at hand is waived.", "6.3"),
        ("What the Borrower has to keep goes up from $5,000,000.00 to $8,000,000.", "6.3"),
        ("The Lender won't ask for warehouse inspections this year.", "7.1"),
        ("The cap of 3.5:1 is now 4.00:1.00.", "6.4"),
        ("What was 2.50 % is now 3%.", "6.5"),
        ("March 31, 2027 becomes June 30, 2027.", "6.5"),
        ('The definition of "Cash Sweep" is replaced.', "1.1"),
        ('A 12" pipe, and the definition of \u201cCash Sweep,\u201d are left out.', "1.1"),
        ("The Borrower (i) says so, (v) means it, and I agree.", ""),
        ("A cap of 13.5 to 1, $5,000, 12.5% and March 3, 2027.", ""),
    ],
)
def test_an_amendment_can_mean_a_section_without_its_number(text: str, named: str) -> None:
    """Then a copy that says the old words again is a change back, and only the amendment in between
    tells."""
    found = _flag(WORDED, WORDED, [section("2", text)])
    assert " ".join(s.section_id for s in found.sections if "amended_since" in s.flags) == named


def test_an_amendment_that_crosses_the_old_words_out_counts_too() -> None:
    crossed = Run(text="$5,000,000", mark="deleted")
    amendment = [section("2", "It has to keep this much: ", crossed)]
    assert flags(WORDED, WORDED, amendment)["6.3"] == ("amended_since",)


@pytest.mark.parametrize(
    "text",
    [
        "The covenant on ready money is amended: eight million dollars in place of five.",
        "The third covenant of the agreement is waived.",
    ],
)
def test_what_an_amendment_says_in_no_known_way_isnt_flagged(text: str) -> None:
    """What the program can't catch. If the next copy says the old words again, only a model can
    notice. docs/model-routing-and-caching.md says so."""
    assert flags(WORDED, WORDED, [section("2", text)])["6.3"] == ()


def test_sections_with_the_same_number_are_kept_apart() -> None:
    """Each annex counts from 1. So a text that moves from one to another is a change, and one of
    two with the same number that is missing is gone."""
    body = [section(f"{n}.1", f"Words of {n}.") for n in range(1, 7)]
    old = [
        *body,
        section("annex-i/1", "Cash is due each March 31."),
        section("annex-ii/1", "Cash is due each June 30."),
        section("annex-iii/1", "The company keeps cash."),
        section("annex-iii/1~2", "The parent pays."),
    ]
    new = [
        *body,
        section("annex-i/1", "Cash is due each June 30."),
        section("annex-ii/1", "Cash is due each June 30."),
        section("annex-iii/1", "The company keeps cash."),
    ]
    found = _flag(new, old)
    assert [s.section_id for s in found.sections if s.flags] == ["annex-i/1"]
    assert found.gone == ("annex-iii/1~2",)
    first_gone = _flag([*new[:-1], section("annex-iii/1", "The parent pays.")], old)
    assert first_gone.gone == ("annex-iii/1",)


def test_an_amendment_with_as_many_numbers_isnt_the_copy_to_compare_with() -> None:
    agreement = [
        section(str(n), f"Words {n}.").model_copy(update={"heading": f"{n}. Topic {n}"})
        for n in range(1, 8)
    ]
    amendment = [
        section(str(n), "Other.").model_copy(update={"heading": f"{n}. Change {n}"})
        for n in range(1, 5)
    ]
    found = _flag(agreement[:-1], agreement, amendment)
    assert found.compared_with == "filing-1"
    assert found.gone == ("7",)


def test_a_new_term_to_look_for_changes_the_fingerprint() -> None:
    fewer = flag(AGREEMENT, [], TERMS[:-1])
    assert fewer.fingerprint != _flag(AGREEMENT).fingerprint


def test_a_short_amendment_isnt_compared() -> None:
    found = _flag([section("1", "Books."), section("2", "Costs.")], AGREEMENT)
    assert found.compared_with is None
    assert found.gone == ()


def test_the_fingerprint_follows_every_word_and_mark() -> None:
    first = _flag(AGREEMENT).fingerprint
    assert first == _flag(list(AGREEMENT), AGREEMENT).fingerprint
    plain = section("9.2", "Insurance.", Run(text=" More.", mark="plain"))
    marked = section("9.2", "Insurance.", Run(text=" More.", mark="inserted"))
    assert (
        len({first, *(_flag([*AGREEMENT[:4], last]).fingerprint for last in (plain, marked))}) == 3
    )


def test_an_unknown_filing_has_no_sections() -> None:
    assert _flag([]).sections == ()
    assert _flag([]).length == 0
