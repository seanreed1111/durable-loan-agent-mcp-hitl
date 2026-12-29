"""Reads the filings that a loan's TOML file lists and saves them. Runs as the owner role."""

import datetime as dt
import hashlib
import json
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.filings.outline import FilingSection, outline
from loan_desk.filings.parsing import UnreadableFiling, parse_filing
from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.seed import SeedConflict
from loan_desk.loanbook.service import sha256_of

Outcome = Literal["added", "read_again", "unchanged"]


class ReadFiling(BaseModel):
    """One filing, parsed and ready to save."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    document_order: int
    title: str
    dated: dt.date
    file_sha256: str
    sections: tuple[FilingSection, ...]


def read_filings(loan_file: LoanFile) -> tuple[ReadFiling, ...]:
    """Parse every file first, so that one that can't be read stops the load before it starts."""
    filings: list[ReadFiling] = []
    for order, filing in enumerate(loan_file.filings):
        html = filing.path.read_bytes()
        try:
            sections = outline(parse_filing(html).blocks)
        except UnreadableFiling as error:
            raise UnreadableFiling(f"{filing.path} can't be read: {error}.") from error
        if not sections:
            raise UnreadableFiling(f"{filing.path} can't be read: it has no text.")
        filings.append(
            ReadFiling(
                document_id=filing.document_id,
                document_order=order,
                title=filing.title,
                dated=filing.dated,
                file_sha256=hashlib.sha256(html).hexdigest(),
                sections=sections,
            )
        )
    return tuple(filings)


async def load_filings(
    engine: AsyncEngine, loan_id: str, filings: Sequence[ReadFiling]
) -> dict[str, Outcome]:
    """Save them in one transaction. The same files again change nothing.

    A different file, title, date or place in the order under an id that is taken is refused:
    quotes that people have approved point into the old one. The same file is saved again when a
    newer parser reads it differently.
    """
    async with engine.begin() as conn:
        outcomes = {filing.document_id: await _save(conn, loan_id, filing) for filing in filings}
        changed = [f for f in filings if outcomes[f.document_id] != "unchanged"]
        if changed:
            await conn.execute(
                text(
                    """
                    SELECT audit.append(NULL, NULL, 'desk-cli', 'filings', 'load_filings', 'ok',
                                        NULL, NULL, CAST(:ids AS jsonb), :sha256)
                    """
                ),
                {
                    "ids": json.dumps(
                        {"loan_id": loan_id, "document_ids": [f.document_id for f in changed]}
                    ),
                    "sha256": sha256_of([f.file_sha256 for f in changed]),
                },
            )
    return outcomes


async def _save(conn: AsyncConnection, loan_id: str, filing: ReadFiling) -> Outcome:
    sections, blocks = _rows(loan_id, filing)
    document = {"loan_id": loan_id, **filing.model_dump(exclude={"sections"})}
    parsed = {"parsed_sha256": sha256_of([sections, blocks])}
    inserted = await conn.execute(
        text(
            """
            INSERT INTO filings.documents (loan_id, document_id, document_order, title, dated,
                                           file_sha256, parsed_sha256)
            VALUES (:loan_id, :document_id, :document_order, :title, :dated,
                    :file_sha256, :parsed_sha256)
            ON CONFLICT DO NOTHING
            """
        ),
        document | parsed,
    )
    if not inserted.rowcount:
        found = await conn.execute(
            text(
                """
                SELECT loan_id, document_id, document_order, title, dated, file_sha256,
                       parsed_sha256
                FROM filings.documents
                WHERE loan_id = :loan_id AND document_id = :document_id
                FOR UPDATE
                """
            ),
            document,
        )
        # No row means that another filing has this one's place in the order.
        saved = dict(found.mappings().one_or_none() or {})
        if saved == document | parsed:
            return "unchanged"
        if saved != document | {"parsed_sha256": saved.get("parsed_sha256")}:
            raise SeedConflict(
                f"{loan_id} already holds a different {filing.document_id}, or another filing in "
                "its place. No filing was changed."
            )
        await conn.execute(
            text(
                """
                UPDATE filings.documents
                SET parsed_sha256 = :parsed_sha256, loaded_at = clock_timestamp()
                WHERE loan_id = :loan_id AND document_id = :document_id
                """
            ),
            document | parsed,
        )
        await conn.execute(
            text(
                "DELETE FROM filings.sections "
                "WHERE loan_id = :loan_id AND document_id = :document_id"
            ),
            document,
        )
    await conn.execute(
        text(
            """
            INSERT INTO filings.sections (loan_id, document_id, section_id, section_order,
                                          heading, current_length)
            VALUES (:loan_id, :document_id, :section_id, :section_order, :heading,
                    :current_length)
            """
        ),
        sections,
    )
    await conn.execute(
        text(
            """
            INSERT INTO filings.blocks (loan_id, document_id, block_no, section_id, kind, runs,
                                        current_text, full_text)
            VALUES (:loan_id, :document_id, :block_no, :section_id, :kind,
                    CAST(:runs AS jsonb), :current_text, :full_text)
            """
        ),
        blocks,
    )
    return "added" if inserted.rowcount else "read_again"


def _rows(
    loan_id: str, filing: ReadFiling
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    key = {"loan_id": loan_id, "document_id": filing.document_id}
    sections: list[dict[str, object]] = []
    blocks: list[dict[str, object]] = []
    for order, section in enumerate(filing.sections):
        sections.append(
            {
                **key,
                "section_id": section.section_id,
                "section_order": order,
                "heading": section.heading,
                "current_length": sum(len(block.current_text) for block in section.blocks),
            }
        )
        for block in section.blocks:
            blocks.append(
                {
                    **key,
                    "block_no": len(blocks),
                    "section_id": section.section_id,
                    "kind": block.kind,
                    "runs": json.dumps([run.model_dump() for run in block.runs]),
                    "current_text": block.current_text,
                    "full_text": block.full_text,
                }
            )
    return sections, blocks
