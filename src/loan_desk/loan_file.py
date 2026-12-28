"""A loan described in a TOML file: what `desk loan seed` writes, and where its filings are.

The file holds no loan terms. Those only get in through a proposal that a person approves.
"""

import datetime as dt
import tomllib
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from loan_desk.loanbook.models import WHOLE_LOAN, Id, Loan, Text
from loan_desk.loanbook.values import ValueKind


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Facility(_Frozen):
    facility_id: Id
    name: Text


class TermDefinition(_Frozen):
    term_key: Id
    label: Text
    value_kind: ValueKind
    is_per_facility: bool


class FilingFile(_Frozen):
    document_id: Id
    title: Text
    dated: dt.date
    path: Path  # relative to the TOML file


class LoanFile(_Frozen):
    loan: Loan
    facilities: tuple[Facility, ...]
    terms: tuple[TermDefinition, ...]
    filings: tuple[FilingFile, ...]  # in filing order

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        for what, ids in (
            ("facility", [WHOLE_LOAN, *(f.facility_id for f in self.facilities)]),
            ("term", [t.term_key for t in self.terms]),
            ("filing", [f.document_id for f in self.filings]),
        ):
            repeated = {i for i in ids if ids.count(i) > 1}
            if repeated:
                raise ValueError(f"{what} ids used twice or reserved: {sorted(repeated)}")
        return self


def read_loan_file(path: Path) -> LoanFile:
    """Read and check the file. Filing paths come back resolved against its folder."""
    loan_file = LoanFile.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    filings = tuple(
        filing.model_copy(update={"path": path.parent / filing.path})
        for filing in loan_file.filings
    )
    return loan_file.model_copy(update={"filings": filings})
