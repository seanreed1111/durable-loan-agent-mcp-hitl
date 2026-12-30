"""A model that follows a script, for the free runs. It always proposes the same changes.

It plays the model in a real agent loop: Claude Code asks it what to do next, and it answers with a
tool call. It doesn't understand the text. The loan book treats its proposals like any others, so
a quote that isn't in the filing is refused.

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

from loan_desk.agent.scripted_api import Block, Request, call, say
from loan_desk.loanbook.models import ProposedFacility, ProposedLine

_PROMPT = re.compile(r"^Loan: (?P<loan_id>\S+)\nFiling: (?P<document_id>\S+)$", re.MULTILINE)
_DATED = re.compile(r"^Dated: (\S+)$", re.MULTILINE)


class ScriptedFiling(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str
    facilities: tuple[ProposedFacility, ...] = ()
    lines: tuple[ProposedLine, ...] = ()


class Script(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    filings: tuple[ScriptedFiling, ...]


def read_script(path: Path) -> Script:
    return Script.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


class ScriptedModel:
    def __init__(self, script: Script) -> None:
        self._script = {filing.document_id: filing for filing in script.filings}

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
        loan = {"loan_id": names["loan_id"]}
        steps = [call("mcp__loanbook__list_term_definitions", **loan)] if is_first else []
        steps.append(call("mcp__filings__get_outline", **names))
        steps += [
            call("mcp__filings__read_section", **names, section_id=section_id)
            for section_id in dict.fromkeys(line.source_section for line in filing.lines)
        ]
        if dated:
            steps.append(
                call("mcp__loanbook__get_terms", **loan, as_of=dated[1], includes_pending=True)
            )
        if filing.lines:
            proposal = filing.model_dump(mode="json", include={"lines", "facilities"})
            steps.append(call("mcp__loanbook__propose_changes", **names, **proposal))
        steps.append(
            call("mcp__loanbook__submit_change_set", **names, has_no_changes=not filing.lines)
        )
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
