"""A model that follows a script, for the free runs. It always proposes the same changes.

It plays the model in a real agent loop: Claude Code asks it what to do next, and it answers with a
tool call. It doesn't understand the text. The loan book treats its proposals like any others, so
a quote that isn't in the filing is refused.

A line of the script can have a ``mistake``, which is what the model proposes first. When a person
rejects that line, it proposes the right one. It can't read the person's reason, so for any other
rejected line it has nothing better to offer.

A filing of the script can have a ``question``. The model asks it unless the message holds the
answer already, and a line with ``only_if`` is proposed only after that answer. It can't read a
person's notes.

A filing can have sections that it ``reads`` and that change nothing. It notes down which of them it
has read, and doesn't read those again. When Claude Code asks it for a summary of the conversation,
it gives one with nothing in it. So how a job goes on after that shows what the database remembers.

It also plays the cheaper model that takes the first look at a long filing. It goes through the
sections that it is given, and points to a line of the script only if the quote is in text that it
was sent. After such a look, the main model reads the sections that it is told to, and proposes a
line only if it was sent the quote. So a change that nobody passes on is missing in the end, as it
would be with a real model. ``overlooks`` names sections about which the first look says nothing.

It keeps no state. What comes next follows from the conversation in the request, so a conversation
that is carried on by another worker goes on there too. A filing that comes again is gone through
again.
"""

import re
import tomllib
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from loan_desk.agent.job_state import DO_AGAIN, LEAVE_ALONE, render_value
from loan_desk.agent.reading_list import READ_THESE
from loan_desk.agent.screening import LOOK_THROUGH
from loan_desk.agent.scripted_api import Block, Request, call, say
from loan_desk.jobs.questions import Question
from loan_desk.loanbook.models import ProposedFacility, ProposedLine
from loan_desk.loanbook.values import TermValue
from loan_desk.mcp_servers.filing_text import as_written
from loan_desk.mcp_servers.screen import LONGEST_QUOTE, NEW_FACILITY

_PROMPT = re.compile(r"^Loan: (?P<loan_id>\S+)\nFiling: (?P<document_id>\S+)$", re.MULTILINE)
_DATED = re.compile(r"^Dated: (\S+)$", re.MULTILINE)
_REDO = re.compile(rf"^{DO_AGAIN}\n((?:- .*\n?)*)", re.MULTILINE)
_NOTED = re.compile(
    r"^- read-(?P<document_id>\S+)-\d+ \(from \S+\): "
    r"<note>Read, nothing tracked: (?P<read>.*)</note>$",
    re.MULTILINE,
)
_SECTIONS_IN_A_NOTE = 10
_TERM = re.compile(r"^- (\S+) \((\S+)\): (.*)$", re.MULTILINE)
_LISTED = re.compile(r"^- (?P<section_id>\S+?)(?:: (?P<why>.*))?$", re.MULTILINE)
_LIST = re.compile(
    rf"^(?P<name>{LOOK_THROUGH}|{READ_THESE})\n(?P<lines>(?:- .*\n?)+)", re.MULTILINE
)
_NOTHING_TO_READ = "They point to none."
_PAGE = re.compile(r"<filing (?P<names>[^>]*)>\n(?P<text>.*?)\n</filing>", re.DOTALL)
_ATTRIBUTE = re.compile(r'(\w+)="([^"]*)"')
_MARK = re.compile(r"</?(?:deleted|inserted)>")


SUMMARY_REQUEST = "create a detailed summary of the conversation"


class ScriptedLine(ProposedLine):
    mistake: TermValue | None = None
    only_if: str | None = None  # the answer, such as passage_2


class ScriptedFiling(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str
    question: Question | None = None
    reads: tuple[str, ...] = ()
    facilities: tuple[ProposedFacility, ...] = ()
    lines: tuple[ScriptedLine, ...] = ()

    def answer_in(self, asked: str) -> str | None:
        """What a person has answered to the question, if the model is told so."""
        if self.question is None:
            return None
        about = f"{re.escape(self.document_id)}, {self.question.kind}"
        found = re.findall(rf"^- {about}, answered .*\(answer (\w+)\)$", asked, re.MULTILINE)
        return found[-1] if found else None

    def proposal(self, asked: str) -> tuple[tuple[ProposedLine, ...], tuple[ProposedFacility, ...]]:
        """The lines and facilities to propose. ``asked`` is what the model is told about the
        filing, or only the part of it that says what to do again."""
        answer = self.answer_in(asked)
        known = [line for line in self.lines if line.only_if in (None, answer)]
        found = _REDO.search(asked)
        if found is None:
            return tuple(_said(line, line.mistake) for line in known), self.facilities
        again = {(key, where): words for key, where, words in _TERM.findall(found[1])}
        lines = tuple(
            _said(line)
            for line in known
            if (words := again.get((line.term_key, line.facility_id)))
            and not ("Rejected:" in words and words.startswith(f"{render_value(line.new_value)},"))
        )
        # The loan has the facility by now if a line that uses it was approved.
        done = asked[found.end() :] if LEAVE_ALONE in asked else ""
        there = {where for _, where, words in _TERM.findall(done) if words != "rejected for good"}
        needed = {line.facility_id for line in lines} - there
        return lines, tuple(f for f in self.facilities if f.facility_id in needed)


class Script(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    filings: tuple[ScriptedFiling, ...]


def _said(line: ScriptedLine, mistake: TermValue | None = None) -> ProposedLine:
    fields = line.model_dump(exclude={"mistake", "only_if"})
    return ProposedLine.model_validate(fields | ({"new_value": mistake} if mistake else {}))


def read_script(path: Path) -> Script:
    return Script.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


class ScriptedModel:
    def __init__(
        self,
        *scripts: Script,
        looks_up_terms_each_time: bool = False,
        overlooks: Collection[str] = (),
    ) -> None:
        """Together they can have only one filing of each name. By default it looks up the loan's
        terms once in a conversation. Every filing takes the same calls if it does so each time,
        whether the conversation is a new one or not."""
        self._looks_up_terms_each_time = looks_up_terms_each_time
        self._overlooks = overlooks
        filings = [filing for script in scripts for filing in script.filings]
        self._script = {filing.document_id: filing for filing in filings}
        if len(self._script) < len(filings):
            raise ValueError("Two of the scripts have a filing of the same name.")

    def __call__(self, request: Request) -> list[Block]:
        if asks_for_summary(request):
            return [say("<summary>Filings were read. Carry on.</summary>")]
        blocks = list(_blocks(request))
        prompts = [i for i, (_, b) in enumerate(blocks) if _PROMPT.search(b.get("text", ""))]
        if not prompts:
            return [say("There is no filing to work on.")]
        prompt = blocks[prompts[-1]][1]["text"]
        since = [block for _, block in blocks[prompts[-1] :]]
        failed = [b for b in since if b["type"] == "tool_result" and b.get("is_error")]
        if failed:
            return [say(f"I can't go on. A tool answered: {_text(failed[-1])}")]

        shown = _shown_in(since)
        listed = _LIST.search(prompt)
        if listed and listed["name"] == LOOK_THROUGH:
            steps, last = self._first_look(prompt, listed["lines"], shown), "done"
        else:
            is_first = self._looks_up_terms_each_time or len(prompts) == 1
            steps, last = self._steps(prompt, shown, is_first=is_first), "This filing is done."
        done = sum(block["type"] == "tool_use" for block in since)
        return [steps[done]] if done < len(steps) else [say(last)]

    def _first_look(self, prompt: str, listed: str, shown: "_Shown") -> list[Block]:
        """The tool calls for the first look, as far as they are known by now."""
        found = _PROMPT.search(prompt)
        assert found is not None
        names = found.groupdict()
        sections = [section["section_id"] for section in _LISTED.finditer(listed)]
        steps = [
            call("mcp__filings__read_section", **names, section_id=section_id, page=page)
            for section_id in sections
            for page in shown.pages(names["document_id"], section_id)
        ]
        filing = self._script.get(names["document_id"])
        passages = []
        for section_id in [s for s in sections if filing and s not in self._overlooks]:
            assert filing is not None
            points_to = [
                (line.term_key, line.source_quote)
                for line in filing.lines
                if line.source_section == section_id
            ]
            points_to += [(NEW_FACILITY, each.source_quote) for each in filing.facilities]
            passages += [
                {"section_id": section_id, "term_key": term_key, "quote": quote[:LONGEST_QUOTE]}
                for term_key, quote in points_to
                if shown.has(names["document_id"], section_id, quote, ("current",))
            ]
        return [*steps, call("mcp__screen__report_passages", passages=passages)]

    def _steps(self, prompt: str, shown: "_Shown", *, is_first: bool) -> list[Block]:
        """The tool calls for one filing, in order, as far as they are known by now."""
        found, dated = _PROMPT.search(prompt), _DATED.search(prompt)
        assert found is not None
        names = found.groupdict()
        filing = self._script.get(names["document_id"])
        if filing is None:
            return [say(f"The script has nothing for {names['document_id']}.")]
        lines, facilities = filing.proposal(prompt)
        question = filing.question if filing.answer_in(prompt) is None else None
        passages = question.passages if question else ()
        read = [(p.document_id, p.section_id) for p in passages]
        to_read = _LIST.search(prompt)
        is_told_what_to_read = to_read is not None or _NOTHING_TO_READ in prompt
        if not is_told_what_to_read:
            read += [(filing.document_id, line.source_section) for line in lines]
        loan = {"loan_id": names["loan_id"]}
        steps = [call("mcp__loanbook__list_term_definitions", **loan)] if is_first else []
        steps.append(call("mcp__filings__get_outline", **names))
        if not is_told_what_to_read:
            steps += _reading(filing, prompt, loan)
        steps += [
            call("mcp__filings__read_section", **loan, document_id=name, section_id=section_id)
            for name, section_id in dict.fromkeys(read)
        ]
        if is_told_what_to_read:
            steps += _reading_what_is_listed(names, to_read["lines"] if to_read else "", shown)
            lines = tuple(
                line
                for line in lines
                if shown.has(filing.document_id, line.source_section, line.source_quote)
            )
            facilities = tuple(f for f in facilities if shown.has_anywhere(f.source_quote))
        if question:
            asks = question.model_dump(mode="json")
            return [*steps, call("mcp__job__ask_person", document_id=filing.document_id, **asks)]
        if dated:
            steps.append(
                call("mcp__loanbook__get_terms", **loan, as_of=dated[1], includes_pending=True)
            )
        if lines:
            proposal = {
                "lines": [line.model_dump(mode="json") for line in lines],
                "facilities": [facility.model_dump(mode="json") for facility in facilities],
            }
            steps.append(call("mcp__loanbook__propose_changes", **names, **proposal))
        steps.append(call("mcp__loanbook__submit_change_set", **names, has_no_changes=not lines))
        steps.append(call("mcp__job__finish_filing", document_id=names["document_id"]))
        return steps


@dataclass(frozen=True)
class _Shown:
    """The filing text that the model was sent since the message: by filing, section and view, each
    page that it has seen, and how many there are."""

    texts: Mapping[tuple[str, str, str], Mapping[int, str]]
    counts: Mapping[tuple[str, str, str], int]

    def pages(self, document_id: str, section_id: str, view: str = "current") -> range:
        """All of them. There is one, as far as it knows, until it has read that."""
        return range(1, self.counts.get((document_id, section_id, view), 1) + 1)

    def has(
        self,
        document_id: str,
        section_id: str,
        quote: str,
        views: Sequence[str] = ("current", "redline"),
    ) -> bool:
        wanted = " ".join(quote.split())
        return any(
            wanted in " ".join(" ".join(text for _, text in sorted(pages.items())).split())
            for view in views
            if (pages := self.texts.get((document_id, section_id, view)))
        )

    def has_anywhere(self, quote: str) -> bool:
        return any(self.has(name, section_id, quote) for name, section_id, _ in self.texts)


def _shown_in(blocks: Sequence[Block]) -> _Shown:
    texts: dict[tuple[str, str, str], dict[int, str]] = {}
    counts: dict[tuple[str, str, str], int] = {}
    for block in blocks:
        if block["type"] != "tool_result":
            continue
        for found in _PAGE.finditer(_text(block)):
            names = dict(_ATTRIBUTE.findall(found["names"]))
            if "section_id" not in names:
                continue
            key = names["document_id"], names["section_id"], names["view"]
            text = as_written(_MARK.sub("", found["text"]))
            texts.setdefault(key, {})[int(names.get("page", 1))] = text
            counts[key] = int(names.get("pages", 1))
    return _Shown(texts, counts)


def _reading_what_is_listed(names: dict[str, str], listed: str, shown: _Shown) -> list[Block]:
    """Each of these sections to its last page, and with its redlines if the message says so."""
    steps: list[Block] = []
    for section in _LISTED.finditer(listed):
        section_id = section["section_id"]
        views = ["current", *(["redline"] if "has redlines" in (section["why"] or "") else [])]
        steps += [
            call("mcp__filings__read_section", **names, section_id=section_id, view=view, page=page)
            for view in views
            for page in shown.pages(names["document_id"], section_id, view)
        ]
    return steps


def _reading(filing: ScriptedFiling, prompt: str, loan: dict[str, str]) -> list[Block]:
    """Read the sections that no note says it has read, with a note after each."""
    name = filing.document_id
    noted = {
        section_id
        for found in _NOTED.finditer(prompt)
        if found["document_id"] == name
        for section_id in found["read"].split(", ")
    }
    steps: list[Block] = []
    for number, section_id in enumerate(filing.reads):
        if section_id in noted:
            continue
        first = number - number % _SECTIONS_IN_A_NOTE
        so_far = ", ".join(filing.reads[first : number + 1])
        steps += [
            call("mcp__filings__read_section", **loan, document_id=name, section_id=section_id),
            call(
                "mcp__job__save_note",
                key=f"read-{name}-{first // _SECTIONS_IN_A_NOTE + 1}",
                text=f"Read, nothing tracked: {so_far}",
            ),
        ]
    return steps


def asks_for_summary(request: Request) -> bool:
    """Claude Code asks for one when a conversation gets too long. It can put a message of its own
    after that one."""
    last = list(_blocks({"messages": request["messages"][-3:]}))
    return any(SUMMARY_REQUEST in block.get("text", "") for _, block in last)


def _blocks(request: Request) -> Iterator[tuple[str, dict[str, Any]]]:
    for message in request["messages"]:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for block in content:
            yield message["role"], block


def _text(result: Block) -> str:
    content = result.get("content", "")
    if isinstance(content, str):
        return content
    return " ".join(block.get("text", "") for block in content)
