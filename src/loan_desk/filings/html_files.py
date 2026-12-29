"""Reads the invented filings from HTML files. Phase 2 replaces it with a real parser.

It knows one layout: an ``<h2 id="...">`` starts each section, and paragraphs follow. Real
filings mark deleted words with strikethrough, which this reader can't tell from live text, so it
refuses a file that has any.
"""

from collections.abc import Sequence
from html.parser import HTMLParser

from loan_desk.loan_file import FilingFile, LoanFile
from loan_desk.ports import Filing, Section

DELETED_TEXT_TAGS = {"s", "strike", "del"}


class _SectionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[tuple[str, list[str], list[str]]] = []  # id, heading, text
        self._in_heading = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        style = (dict(attrs).get("style") or "").lower()
        if tag in DELETED_TEXT_TAGS or "line-through" in style:
            raise ValueError("this reader can't handle deleted text yet")
        if tag == "h2":
            section_id = dict(attrs).get("id")
            if not section_id:
                raise ValueError("a section heading has no id")
            self.sections.append((section_id, [], []))
            self._in_heading = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2":
            self._in_heading = False
        elif tag == "p":
            self.handle_data(" ")  # so two paragraphs don't run together

    def handle_data(self, data: str) -> None:
        if self.sections:
            _, heading, text = self.sections[-1]
            (heading if self._in_heading else text).append(data)


def _read_sections(filing: FilingFile) -> list[Section]:
    parser = _SectionParser()
    parser.feed(filing.path.read_text(encoding="utf-8"))
    parser.close()
    return [
        Section(
            section_id=section_id,
            heading=" ".join("".join(heading).split()),
            text=" ".join("".join(text).split()),
        )
        for section_id, heading, text in parser.sections
    ]


class HtmlFileFilings:
    """A FilingStore over the files that one loan's TOML file lists."""

    def __init__(self, loan_file: LoanFile) -> None:
        self._loan_id = loan_file.loan.loan_id
        self._filings = loan_file.filings

    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        if loan_id != self._loan_id:
            return []
        return [
            Filing(
                document_id=filing.document_id,
                document_order=order,
                title=filing.title,
                dated=filing.dated,
            )
            for order, filing in enumerate(self._filings)
        ]

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        if loan_id != self._loan_id:
            return []
        for filing in self._filings:
            if filing.document_id == document_id:
                return _read_sections(filing)
        return []
