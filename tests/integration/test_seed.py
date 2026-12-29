import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.loanbook.seed import SeedConflict, seed_loan
from tests.integration.conftest import Desk
from tests.support import tiny_loan

pytestmark = pytest.mark.integration


async def test_seeding_twice_writes_once(owner: AsyncEngine) -> None:
    assert await seed_loan(owner, tiny_loan()) is True
    assert await seed_loan(owner, tiny_loan()) is False


async def test_a_seed_never_changes_what_is_there(desk: Desk) -> None:
    loan_file = tiny_loan()
    renamed = loan_file.loan.model_copy(update={"borrower": "Somebody else"})
    term = loan_file.terms[0].model_copy(update={"term_key": "brand_new"})
    changed = loan_file.model_copy(update={"loan": renamed, "terms": (term, *loan_file.terms)})
    with pytest.raises(SeedConflict, match="different tiny-loan"):
        await seed_loan(desk.owner, changed)
    assert await desk.count("loanbook.term_definitions") == 3
    (loan,) = await desk.loan_book.list_loans()
    assert loan == loan_file.loan


async def test_a_seed_can_add_terms_to_track(desk: Desk) -> None:
    loan_file = tiny_loan()
    term = loan_file.terms[0].model_copy(update={"term_key": "brand_new"})
    changed = loan_file.model_copy(update={"terms": (*loan_file.terms, term)})
    assert await seed_loan(desk.owner, changed) is True
    assert await desk.count("loanbook.term_definitions") == 4
