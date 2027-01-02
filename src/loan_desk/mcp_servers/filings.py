"""The filings server: lists, reads, searches and compares filings. It can't change anything."""

import asyncio
from collections.abc import Sequence
from typing import Annotated, Literal
from xml.sax.saxutils import quoteattr

from mcp.server.auth.provider import TokenVerifier
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from loan_desk.loanbook.models import TermDefinition
from loan_desk.mcp_servers.filing_text import as_it_reads, as_marked, compare, harmless, pages
from loan_desk.mcp_servers.identity import ScopedServer
from loan_desk.ports import AuditLog, Filing, FilingFlags, FilingStore, Section

SECTIONS_PER_PAGE = 200
MOST_HITS = 20
HIT_LENGTH = 600

LoanId = Annotated[str, Field(description="The loan, as given in the task.")]
DocumentId = Annotated[str, Field(description="A document_id from list_filings.")]
SectionId = Annotated[str, Field(description="A section_id from get_outline.")]
Page = Annotated[int, Field(ge=1, description="Long results come in pages, from 1.")]

_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def filings_server(
    store: FilingStore, verifier: TokenVerifier, issuer: str, log: AuditLog
) -> ScopedServer:
    server = ScopedServer("filings", verifier=verifier, issuer=issuer, log=log)

    @server.tool(annotations=_READ_ONLY)
    async def list_filings(loan_id: LoanId) -> list[Filing]:
        """The loan's filings in filing order: ids, titles and dates."""
        return list(await store.list_filings(loan_id))

    @server.tool(annotations=_READ_ONLY, structured_output=False)
    async def get_outline(loan_id: LoanId, document_id: DocumentId, page: Page = 1) -> str:
        """The sections of one filing: id, heading, length, and whether it marks words as deleted
        or inserted."""
        sections = await store.get_outline(loan_id, document_id)
        if not sections:
            raise _no_filing(loan_id, document_id)
        lines = [
            f"{section.section_id} | {harmless(section.heading)} | {section.length} characters"
            + (" | has redlines" if section.has_redlines else "")
            for section in sections
        ]
        size = SECTIONS_PER_PAGE
        chunks = ["\n".join(lines[i : i + size]) for i in range(0, len(lines), size)]
        return _in_tags(chunks, page, document_id=document_id, view="outline")

    @server.tool(annotations=_READ_ONLY, structured_output=False)
    async def read_section(
        loan_id: LoanId,
        document_id: DocumentId,
        section_id: SectionId,
        view: Annotated[
            Literal["current", "redline"],
            Field(
                description="'current' leaves out the words that the filing strikes out. "
                "'redline' has them too, and shows which words were deleted or inserted."
            ),
        ] = "current",
        page: Page = 1,
    ) -> str:
        """The text of one section."""
        section = await _section(store, loan_id, document_id, section_id)
        paragraphs = as_it_reads(section.text) if view == "current" else as_marked(section.blocks)
        return _in_tags(
            pages(paragraphs), page, document_id=document_id, section_id=section_id, view=view
        )

    @server.tool(annotations=_READ_ONLY, structured_output=False)
    async def search_filings(
        loan_id: LoanId,
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=200,
                description='Words that must all be there. "In quotes" for words side by side, '
                "or between alternatives.",
            ),
        ],
        document_id: Annotated[
            str | None, Field(description="Search one filing. Leave it out for all of them.")
        ] = None,
    ) -> str:
        """Search the current text of the filings. Each result is the start of one paragraph."""
        hits = await store.search(loan_id, query, document_id=document_id, limit=MOST_HITS)
        if not hits:
            return "Nothing found. Try fewer words, or other ones."
        return "\n".join(
            _in_tags(
                [harmless(hit.text[:HIT_LENGTH]) + (" ..." if len(hit.text) > HIT_LENGTH else "")],
                1,
                document_id=hit.document_id,
                section_id=hit.section_id,
                view="search",
            )
            for hit in hits
        )

    @server.tool(annotations=_READ_ONLY, structured_output=False)
    async def compare_section(
        loan_id: LoanId,
        section_id: SectionId,
        old_document_id: DocumentId,
        new_document_id: DocumentId,
        new_section_id: Annotated[
            str | None, Field(description="Only if the section has another id in the new filing.")
        ] = None,
        page: Page = 1,
    ) -> str:
        """What changed in a section between two filings, word by word, in their current text."""
        new_id = new_section_id or section_id
        old = await _section(store, loan_id, old_document_id, section_id)
        new = await _section(store, loan_id, new_document_id, new_id)
        changes = await asyncio.to_thread(compare, old.text.split("\n"), new.text.split("\n"))
        return _in_tags(
            pages(changes),
            page,
            document_id=new_document_id,
            section_id=new_id,
            view=f"changes since {old_document_id}",
        )

    @server.tool(annotations=_READ_ONLY)
    async def has_quote(
        loan_id: LoanId, document_id: DocumentId, section_id: SectionId, quote: str
    ) -> bool:
        """Whether a section says these words now. For the worker, never for the agent."""
        return await store.has_quote(loan_id, document_id, section_id, quote)

    @server.tool(annotations=_READ_ONLY)
    async def flag_sections(
        loan_id: LoanId, document_id: DocumentId, terms: list[TermDefinition]
    ) -> FilingFlags:
        """Which sections may change one of these terms, by fixed rules. For the worker, never for
        a model."""
        return await store.flag_sections(loan_id, document_id, terms)

    return server


async def _section(store: FilingStore, loan_id: str, document_id: str, section_id: str) -> Section:
    section = await store.read_section(loan_id, document_id, section_id)
    if section is None:
        if not await store.get_outline(loan_id, document_id):
            raise _no_filing(loan_id, document_id)
        raise ToolError(f"{document_id} has no section {section_id}. get_outline lists its ids.")
    return section


def _no_filing(loan_id: str, document_id: str) -> ToolError:
    return ToolError(f"Loan {loan_id} has no filing {document_id}. list_filings lists the ids.")


def _in_tags(chunks: Sequence[str], page: int, **names: str) -> str:
    if page > len(chunks):
        raise ToolError(f"There is no page {page}. The last one is {len(chunks)}.")
    shown = " ".join(f"{name}={quoteattr(value)}" for name, value in names.items())
    count = f' page="{page}" pages="{len(chunks)}"' if len(chunks) > 1 else ""
    return f"<filing {shown}{count}>\n{chunks[page - 1]}\n</filing>"
