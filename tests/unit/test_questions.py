"""The questions that the agent can put to a person, and the words that the program gives them."""

import datetime as dt
import json
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from loan_desk.jobs.questions import (
    Answer,
    FacilityChoice,
    Form,
    Passage,
    Question,
    QuestionKind,
    answer_schema,
    asked,
    choices,
    chosen_facility,
    chosen_passage,
    problem_with,
)

WORDS = "Zebra words that only the filing and the agent use"
ONE = Passage(document_id="waiver", section_id="Zebra 1", quote=f"{WORDS}, one")
TWO = Passage(document_id="waiver", section_id="Zebra 2", quote=f"{WORDS}, two")
PASSAGES: dict[QuestionKind, tuple[Passage, ...]] = {
    "missing_document": (ONE,),
    "conflicting_sources": (ONE, TWO),
    "unclear_facility": (ONE,),
}
KINDS = list(PASSAGES)


def form_of(kind: QuestionKind, **changes: Any) -> Form:
    facilities = (
        FacilityChoice(facility_id="initial", name="Zebra Term Loan"),
        FacilityChoice(facility_id="extra", name="Zebra Extra Loan", is_proposed=True),
    )
    return Form(
        form_id=UUID(int=1),
        job_id=UUID(int=2),
        loan_id="tiny-loan",
        document_id="waiver",
        kind=kind,
        passages=PASSAGES[kind],
        facilities=facilities if kind == "unclear_facility" else (),
        why="Zebra reasons",
        state="open",
        asked_at=dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
        **changes,
    )


@pytest.mark.parametrize("kind", KINDS)
def test_the_program_words_the_question_and_its_answers(kind: QuestionKind) -> None:
    form = form_of(kind)
    worded = json.dumps([asked(form), [c.model_dump() for c in choices(form)], answer_schema(form)])
    assert "Zebra" not in worded  # nothing from the filing, and nothing from the agent
    assert asked(form).endswith("?")


@pytest.mark.parametrize(
    ("kind", "offered"),
    [
        ("missing_document", ["we_have_it", "we_do_not_have_it"]),
        ("conflicting_sources", ["passage_1", "passage_2", "none_of_these"]),
        ("unclear_facility", ["facility_1", "facility_2", "none_of_these"]),
    ],
)
def test_the_schema_offers_what_the_program_takes(kind: QuestionKind, offered: list[str]) -> None:
    form = form_of(kind)
    schema = answer_schema(form)
    assert [each["const"] for each in schema["properties"]["choice"]["oneOf"]] == offered
    assert [c.value for c in choices(form)] == offered
    for value in offered:
        needs_note = value == "none_of_these"
        assert (problem_with(form, Answer(choice=value)) is not None) == needs_note
        assert problem_with(form, Answer(choice=value, note="Ask the bank.")) is None
    assert ("then" in schema) == ("none_of_these" in offered)
    for other in ("", "passage_0", "passage_3", "facility_3", "initial", "Passage 1"):
        assert problem_with(form, Answer(choice=other, note="x")) == "Choose one of the answers."


def test_an_answer_names_what_was_chosen() -> None:
    second = form_of("conflicting_sources", answer=Answer(choice="passage_2"))
    assert chosen_passage(second) == TWO
    assert chosen_facility(second) is None
    facility = chosen_facility(form_of("unclear_facility", answer=Answer(choice="facility_2")))
    assert facility is not None
    assert facility.facility_id == "extra"
    assert chosen_passage(form_of("conflicting_sources")) is None
    none = form_of("conflicting_sources", answer=Answer(choice="none_of_these", note="No."))
    assert chosen_passage(none) is None


@pytest.mark.parametrize(
    ("kind", "passages", "problem"),
    [
        ("missing_document", (), "takes one passage"),
        ("missing_document", (ONE, TWO), "takes one passage"),
        ("unclear_facility", (ONE, TWO), "takes one passage"),
        ("conflicting_sources", (ONE,), "takes 2 to 4"),
        ("conflicting_sources", (ONE, TWO, ONE, TWO, ONE), "takes 2 to 4"),
        (
            "conflicting_sources",
            (ONE, ONE.model_copy(update={"quote": ONE.quote.replace(" ", "\n ")})),
            "the same",
        ),
    ],
)
def test_a_question_needs_the_right_passages(
    kind: QuestionKind, passages: tuple[Passage, ...], problem: str
) -> None:
    with pytest.raises(ValidationError, match=problem):
        Question(kind=kind, passages=passages, why="It matters.")


def test_what_people_and_the_agent_write_has_a_limit() -> None:
    with pytest.raises(ValidationError):
        Question(kind="missing_document", passages=(ONE,), why="x" * 501)
    with pytest.raises(ValidationError):
        Passage(document_id="waiver", section_id="1", quote="x" * 601)
    with pytest.raises(ValidationError):
        Passage(document_id="waiver", section_id="1", quote="short")
    with pytest.raises(ValidationError):
        Answer(choice="passage_1", note="x" * 501)
    with pytest.raises(ValidationError):
        Answer(choice="passage_1", note="a\0b")
    assert Answer(choice="passage_1", note="  ").note is None
