"""The filings in Postgres, read only."""

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.ports import Filing, Section


class PostgresFilingStore:
    """A FilingStore over what ``filings/load.py`` saved."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    """
                    SELECT document_id, document_order, title, dated FROM filings.documents
                    WHERE loan_id = :loan_id ORDER BY document_order
                    """
                ),
                {"loan_id": loan_id},
            )
            return [Filing.model_validate(dict(row)) for row in rows.mappings()]

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    """
                    SELECT s.section_id, s.heading,
                           coalesce(string_agg(b.current_text, E'\\n' ORDER BY b.block_no)
                                    FILTER (WHERE b.current_text <> ''), '') AS text
                    FROM filings.sections s
                    JOIN filings.blocks b USING (loan_id, document_id, section_id)
                    WHERE s.loan_id = :loan_id AND s.document_id = :document_id
                    GROUP BY s.section_id, s.heading, s.section_order
                    ORDER BY s.section_order
                    """
                ),
                {"loan_id": loan_id, "document_id": document_id},
            )
            return [Section.model_validate(dict(row)) for row in rows.mappings()]
