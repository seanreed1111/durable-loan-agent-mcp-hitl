"""What the agent can ask a person, and how it is put to them.

The agent picks one of three kinds of question, and names the passages that it is about. The words
of the question and of its answers are from here. So a filing that got the agent to ask something
still can't word the form. What the agent adds is shown as what the agent says, and nowhere else.

Plain models and functions, without a database: ``forms.py`` keeps the questions.
"""

import datetime as dt
from collections.abc import Sequence
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from loan_desk.loanbook.models import Id

QuestionKind = Literal["missing_document", "conflicting_sources", "unclear_facility"]
FormState = Literal["open", "answered", "closed"]

LONGEST_QUOTE = 600
LONGEST_WHY = 500
LONGEST_NOTE = 500
MOST_PASSAGES = 4
MOST_QUESTIONS = 3  # for one filing in one job, so that an agent can't go on asking

HAVE_IT, HAVE_IT_NOT, NONE_OF_THESE = "we_have_it", "we_do_not_have_it", "none_of_these"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class Passage(_Frozen):
    """Words of a filing. The program has looked them up there before anybody sees them."""

    document_id: Id
    section_id: Annotated[str, Field(min_length=1, max_length=200)]
    quote: Annotated[str, Field(min_length=10, max_length=LONGEST_QUOTE)]


class Question(_Frozen):
    """What the agent sends."""

    kind: QuestionKind
    passages: tuple[Passage, ...]
    why: Annotated[str, Field(min_length=1, max_length=LONGEST_WHY)]

    @model_validator(mode="after")
    def _has_the_right_passages(self) -> Self:
        if self.kind != "conflicting_sources":
            if len(self.passages) != 1:
                raise ValueError(f"A question of kind {self.kind} takes one passage.")
        elif not 2 <= len(self.passages) <= MOST_PASSAGES:
            raise ValueError(f"conflicting_sources takes 2 to {MOST_PASSAGES} passages.")
        elif len({_same_words(passage) for passage in self.passages}) < len(self.passages):
            raise ValueError("Two of the passages are the same.")
        return self


def _same_words(passage: Passage) -> tuple[str, str, str]:
    return passage.document_id, passage.section_id, " ".join(passage.quote.split())


class FacilityChoice(_Frozen):
    """A facility as it was when the question was asked."""

    facility_id: str
    name: str
    is_proposed: bool = False  # by the agent, and nobody has approved it yet


class Answer(_Frozen):
    """What a person sends back."""

    choice: str = Field(max_length=50, description="The value of one of the question's choices.")
    note: Annotated[str, Field(max_length=LONGEST_NOTE, pattern=r"^[^\x00]*$")] | None = Field(
        default=None, description="Anything that the agent should know as well."
    )

    @field_validator("note")
    @classmethod
    def _an_empty_note_is_none(cls, value: str | None) -> str | None:
        return value or None


class Form(BaseModel):
    """A question, and its answer once there is one."""

    model_config = ConfigDict(frozen=True)

    form_id: UUID
    job_id: UUID
    loan_id: str
    document_id: str  # the filing that waits for the answer
    kind: QuestionKind
    passages: tuple[Passage, ...]
    facilities: tuple[FacilityChoice, ...] = ()  # for unclear_facility
    why: str
    state: FormState
    asked_at: dt.datetime
    answer: Answer | None = None
    answered_by: str | None = None
    answered_by_name: str | None = None
    answered_at: dt.datetime | None = None
    closed_because: str | None = None


class Choice(BaseModel):
    """One answer that a person can pick."""

    model_config = ConfigDict(frozen=True)

    value: str
    label: str
    needs_note: bool = False


def asked(form: Form) -> str:
    """The question itself."""
    return {
        "missing_document": "The agent can't find a document that this passage mentions among the "
        "loan's filings. Do you have it?",
        "conflicting_sources": "The agent reads these passages as saying different things. Which "
        "one should it go by?",
        "unclear_facility": "The agent can't tell which facility this passage is about. Which one "
        "is it?",
    }[form.kind]


def choices(form: Form) -> Sequence[Choice]:
    if form.kind == "missing_document":
        return (
            Choice(value=HAVE_IT, label="Yes, we have it"),
            Choice(value=HAVE_IT_NOT, label="No, we don't have it"),
        )
    name, offered = (
        ("passage", len(form.passages))
        if form.kind == "conflicting_sources"
        else ("facility", len(form.facilities))
    )
    return (
        *(
            Choice(value=f"{name}_{number}", label=f"{name.capitalize()} {number}")
            for number in range(1, offered + 1)
        ),
        Choice(value=NONE_OF_THESE, label="None of these. My note says more", needs_note=True),
    )


def problem_with(form: Form, answer: Answer) -> str | None:
    """Why this can't be the answer to this question, in words for the person who sent it."""
    chosen = next((c for c in choices(form) if c.value == answer.choice), None)
    if chosen is None:
        return "Choose one of the answers."
    if chosen.needs_note and not answer.note:
        return "That answer needs a note. The agent goes by it."
    return None


def answer_schema(form: Form) -> dict[str, Any]:
    """The answer as JSON Schema, for a program that wants to show a form of its own. It has no
    words of the agent or of a filing in it."""
    offered = choices(form)
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": asked(form),
        "type": "object",
        "properties": {
            "choice": {
                "title": "Answer",
                "type": "string",
                "oneOf": [{"const": c.value, "title": c.label} for c in offered],
            },
            "note": {
                "title": "Note for the agent",
                "type": ["string", "null"],
                "maxLength": LONGEST_NOTE,
            },
        },
        "required": ["choice"],
        "additionalProperties": False,
    }
    if needing := [c.value for c in offered if c.needs_note]:
        schema["if"] = {"properties": {"choice": {"enum": needing}}}
        schema["then"] = {
            "required": ["note"],
            "properties": {"note": {"type": "string", "minLength": 1}},
        }
    return schema


def chosen_passage(form: Form) -> Passage | None:
    """The one that a person picked."""
    return _picked("passage", form.passages, form.answer)


def chosen_facility(form: Form) -> FacilityChoice | None:
    return _picked("facility", form.facilities, form.answer)


def _picked[T](name: str, offered: Sequence[T], answer: Answer | None) -> T | None:
    if answer is None:
        return None
    return next(
        (item for n, item in enumerate(offered, start=1) if answer.choice == f"{name}_{n}"), None
    )
