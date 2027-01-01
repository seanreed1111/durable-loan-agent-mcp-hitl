"""A model that follows a script, for the free runs. It always proposes the same changes.

It plays the model in a real agent loop: Claude Code asks it what to do next, and it answers with a
tool call. It doesn't understand the text. The loan book treats its proposals like any others, so
a quote that isn't in the filing is refused.

A line of the script can have a ``mistake``, which is what the model proposes first. When a person
rejects that line, it proposes the right one. It can't read the person's reason, so for any other
rejected line it has nothing better to offer.

A filing of the script can have a ``question``. The model asks it unless the message holds the
answer already, and a line with ``only_if`` is proposed only after that answer. It can't read notes.

It keeps no state. What comes next follows from the conversation in the request, so a conversation
that is carried on by another worker goes on there too. A filing that comes again is gone through
again.
"""

import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from loan_desk.agent.job_state import DO_AGAIN, LEAVE_ALONE
from loan_desk.agent.scripted_api import Block, Request, call, say
from loan_desk.jobs.questions import Question
from loan_desk.loanbook.models import ProposedFacility, ProposedLine
from loan_desk.loanbook.values import TermValue
from loan_desk.mcp_servers.filing_text import harmless

_PROMPT = re.compile(r"^Loan: (?P<loan_id>\S+)\nFiling: (?P<document_id>\S+)$", re.MULTILINE)
_DATED = re.compile(r"^Dated: (\S+)$", re.MULTILINE)
_REDO = re.compile(rf"^{DO_AGAIN}\n((?:- .*\n?)*)", re.MULTILINE)
_TERM = re.compile(r"^- (\S+) \((\S+)\): (.*)$", re.MULTILINE)


class ScriptedLine(ProposedLine):
    mistake: TermValue | None = None
    only_if: str | None = None  # the answer, such as passage_2


class ScriptedFiling(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str
    question: Question | None = None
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
            and not ("Rejected:" in words and words.startswith(f"{harmless(str(line.new_value))},"))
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
    def __init__(self, *scripts: Script) -> None:
        """Together they can have only one filing of each name."""
        filings = [filing for script in scripts for filing in script.filings]
        self._script = {filing.document_id: filing for filing in filings}
        if len(self._script) < len(filings):
            raise ValueError("Two of the scripts have a filing of the same name.")

    def __call__(self, request: Request) -> list[Block]:
        blocks = list(_blocks(request))
        prompts = [i for i, (_, b) in enumerate(blocks) if _PROMPT.search(b.get("text", ""))]
        if not prompts:
            return [say("There is no filing to work on.")]
        prompt = blocks[prompts[-1]][1]["text"]
        since = [block for _, block in blocks[prompts[-1] :]]
        failed = [b for b in since if b["type"] == "tool_result" and b.get("is_error")]
        if failed:
            return [say(f"I can't go on. A tool answered: {_text(failed[-1])}")]

        steps = self._steps(prompt, is_first=len(prompts) == 1)
        done = sum(block["type"] == "tool_use" for block in since)
        return [steps[done]] if done < len(steps) else [say("This filing is done.")]

    def _steps(self, prompt: str, *, is_first: bool) -> list[Block]:
        """The tool calls for one filing, in order."""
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
        read += [(filing.document_id, line.source_section) for line in lines]
        loan = {"loan_id": names["loan_id"]}
        steps = [call("mcp__loanbook__list_term_definitions", **loan)] if is_first else []
        steps.append(call("mcp__filings__get_outline", **names))
        steps += [
            call("mcp__filings__read_section", **loan, document_id=name, section_id=section_id)
            for name, section_id in dict.fromkeys(read)
        ]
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
