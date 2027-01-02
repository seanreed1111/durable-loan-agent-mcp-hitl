"""Which model does which step, and why. All of it is fixed rules."""

import pytest
from pydantic import ValidationError

from loan_desk.agent.router import MODEL, OneModelRouter, router_of
from loan_desk.ports import FilingFacts, RouteStep
from loan_desk.settings import Settings

SHORT, LONG = FilingFacts(tokens=7_999), FilingFacts(tokens=8_000)
HAIKU = "claude-haiku-5-5"


def settings(**changes: object) -> Settings:
    return Settings.model_validate({"uses_model_routing": True} | changes)


def test_routing_is_off_unless_switched_on() -> None:
    router = router_of(Settings(_env_file=None))
    assert isinstance(router, OneModelRouter)
    steps: tuple[RouteStep, ...] = ("first_look", "filing", "redo")
    for facts in (None, SHORT, LONG):
        routes = [router.route(step, facts) for step in steps]
        assert routes[0] is None
        assert [(r.model, r.effort) for r in routes[1:] if r] == [("claude-opus-5-5", "medium")] * 2


@pytest.mark.parametrize(
    ("step", "facts", "model", "effort", "reason"),
    [
        (
            "first_look", LONG, HAIKU, "low",
            "A long filing, about 8,000 tokens. A cheaper model looks for passages that matter.",
        ),
        (
            "filing", SHORT, MODEL, "medium",
            "A short filing, about 7,999 tokens. The main model reads all of it.",
        ),
        (
            "filing", FilingFacts(tokens=9_000, is_all_flagged=True), MODEL, "medium",
            "A long filing, about 9,000 tokens, and fixed rules point to every section of it. The "
            "main model reads all of it.",
        ),
        (
            "filing", FilingFacts(tokens=9_000, first_look="done"), MODEL, "medium",
            "The main model reads what was passed on, and decides.",
        ),
        (
            "filing", FilingFacts(tokens=9_000, first_look="failed"), MODEL, "medium",
            "The first look didn't work, so the main model reads all of it.",
        ),
        (
            "redo", None, MODEL, "high",
            "Part of it has to be done again, so the main model does it, with more effort.",
        ),
    ],
)  # fmt: skip
def test_the_table_of_routes(
    step: RouteStep, facts: FilingFacts | None, model: str, effort: str, reason: str
) -> None:
    route = router_of(settings()).route(step, facts)
    assert route is not None
    assert (route.step, route.model, route.effort, route.reason) == (step, model, effort, reason)


@pytest.mark.parametrize("facts", [None, SHORT, FilingFacts(tokens=900_000, is_all_flagged=True)])
def test_what_never_gets_a_first_look(facts: FilingFacts | None) -> None:
    assert router_of(settings()).route("first_look", facts) is None


def test_the_cheaper_model_never_decides() -> None:
    router = router_of(settings(screen_model="claude-sonnet-5-6", screen_min_tokens=1))
    for first_look in (None, "done", "failed"):
        for step in ("filing", "redo"):
            route = router.route(step, FilingFacts(tokens=9_000, first_look=first_look))
            assert route is not None
            assert route.model == MODEL
    look = router.route("first_look", SHORT)
    assert look is not None
    assert look.model == "claude-sonnet-5-6"


@pytest.mark.parametrize(
    "changes",
    [
        {"screen_model": "gpt-5"},
        {"screen_model": "claude-haiku-5-5 --dangerous"},
        {"screen_effort": "none"},
        {"screen_min_tokens": 0},
        {"screen_stop_tokens": 39_999},
        {"screen_stop_tokens": 150_001},
    ],
)
def test_settings_that_make_no_sense_are_refused(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        settings(**changes)
