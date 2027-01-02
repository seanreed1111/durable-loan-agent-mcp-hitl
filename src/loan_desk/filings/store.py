"""The filings in Postgres, read only."""

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.filings.quotes import find_quote
from loan_desk.filings.signals import flags_of
from loan_desk.loanbook.models import TermDefinition
from loan_desk.ports import Filing, FilingFlags, SearchHit, Section, SectionSummary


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

    async def get_outline(self, loan_id: str, document_id: str) -> Sequence[SectionSummary]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    """
                    SELECT s.section_id, s.heading, s.current_length AS length,
                           EXISTS (
                             SELECT FROM filings.blocks b
                             WHERE b.loan_id = s.loan_id AND b.document_id = s.document_id
                               AND b.section_id = s.section_id
                               AND (b.runs @> '[{"mark": "deleted"}]'
                                    OR b.runs @> '[{"mark": "inserted"}]')
                           ) AS has_redlines
                    FROM filings.sections s
                    WHERE s.loan_id = :loan_id AND s.document_id = :document_id
                    ORDER BY s.section_order
                    """
                ),
                {"loan_id": loan_id, "document_id": document_id},
            )
            return [SectionSummary.model_validate(dict(row)) for row in rows.mappings()]

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        return await self._read(loan_id, document_id, None)

    async def read_section(self, loan_id: str, document_id: str, section_id: str) -> Section | None:
        return next(iter(await self._read(loan_id, document_id, section_id)), None)

    async def has_quote(self, loan_id: str, document_id: str, section_id: str, quote: str) -> bool:
        section = await self.read_section(loan_id, document_id, section_id)
        return section is not None and find_quote(section, quote) == "current"

    async def flag_sections(
        self, loan_id: str, document_id: str, terms: Sequence[TermDefinition]
    ) -> FilingFlags:
        return await flags_of(self, loan_id, document_id, terms)

    async def _read(
        self, loan_id: str, document_id: str, section_id: str | None
    ) -> Sequence[Section]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    """
                    SELECT s.section_id, s.heading,
                           jsonb_agg(b.runs ORDER BY b.block_no) AS blocks
                    FROM filings.sections s
                    JOIN filings.blocks b USING (loan_id, document_id, section_id)
                    WHERE s.loan_id = :loan_id AND s.document_id = :document_id
                      AND (CAST(:section_id AS text) IS NULL OR s.section_id = :section_id)
                    GROUP BY s.section_id, s.heading, s.section_order
                    ORDER BY s.section_order
                    """
                ),
                {"loan_id": loan_id, "document_id": document_id, "section_id": section_id},
            )
            return [Section.model_validate(dict(row)) for row in rows.mappings()]

    async def search(
        self, loan_id: str, query: str, *, document_id: str | None = None, limit: int = 20
    ) -> Sequence[SearchHit]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    """
                    SELECT b.document_id, b.section_id, b.current_text AS text
                    FROM filings.blocks b
                    JOIN filings.documents d USING (loan_id, document_id)
                    CROSS JOIN websearch_to_tsquery('english', :query) AS words
                    WHERE b.loan_id = :loan_id AND b.current_search @@ words
                      AND (CAST(:document_id AS text) IS NULL OR b.document_id = :document_id)
                    ORDER BY ts_rank_cd(b.current_search, words) DESC, d.document_order, b.block_no
                    LIMIT :limit
                    """
                ),
                {"loan_id": loan_id, "query": query, "document_id": document_id, "limit": limit},
            )
            return [SearchHit.model_validate(dict(row)) for row in rows.mappings()]
