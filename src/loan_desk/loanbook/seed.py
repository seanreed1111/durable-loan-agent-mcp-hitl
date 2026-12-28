"""Write a loan, its first facilities and the term definitions. Runs as the owner role."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.models import WHOLE_LOAN
from loan_desk.loanbook.service import sha256_of


class SeedConflict(Exception):
    """The loan book already holds something different under the same id."""


async def seed_loan(engine: AsyncEngine, loan_file: LoanFile) -> bool:
    """True if anything was written. The same file again changes nothing."""
    loan = loan_file.loan
    facilities = {WHOLE_LOAN: "Whole loan"} | {f.facility_id: f.name for f in loan_file.facilities}
    rows = [
        ("loanbook.loans", ("loan_id",), loan.model_dump()),
        *(
            (
                "loanbook.facilities",
                ("loan_id", "facility_id"),
                {"loan_id": loan.loan_id, "facility_id": facility_id, "name": name},
            )
            for facility_id, name in facilities.items()
        ),
        *(
            ("loanbook.term_definitions", ("term_key",), term.model_dump())
            for term in loan_file.terms
        ),
    ]
    written = 0
    async with engine.begin() as conn:
        for table, key, row in rows:
            # Table and column names come from the code above, never from the file.
            columns = ", ".join(row)
            values = ", ".join(f":{column}" for column in row)
            inserted = await conn.execute(
                text(f"INSERT INTO {table} ({columns}) VALUES ({values}) ON CONFLICT DO NOTHING"),
                row,
            )
            written += inserted.rowcount
            where = " AND ".join(f"{column} = :{column}" for column in key)
            saved = await conn.execute(text(f"SELECT {columns} FROM {table} WHERE {where}"), row)
            if dict(saved.mappings().one()) != row:
                name = " ".join(str(row[column]) for column in key)
                raise SeedConflict(f"{table} already holds a different {name}. Nothing changed.")
        if written:
            await conn.execute(
                text(
                    """
                    SELECT audit.append(NULL, NULL, 'desk-cli', 'loanbook', 'seed_loan', 'ok',
                                        NULL, NULL, CAST(:ids AS jsonb), :sha256)
                    """
                ),
                {
                    "ids": json.dumps({"loan_id": loan.loan_id}),
                    "sha256": sha256_of(loan_file.model_dump(mode="json", exclude={"filings"})),
                },
            )
    return written > 0
