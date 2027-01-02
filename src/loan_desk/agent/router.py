"""Decides which model does which step of a job. The program decides, by fixed rules, and no model
has a say in it.

By default, one model does everything. With ``DESK_USES_MODEL_ROUTING``, a cheaper model goes
through a long filing first and lists passages that may change a tracked term. The main model then
reads those, and makes every decision itself. ``docs/model-routing-and-caching.md`` says why.
"""

from dataclasses import dataclass

from loan_desk.ports import Effort, FilingFacts, ModelRouter, Route, RouteStep
from loan_desk.settings import Settings

MODEL = "claude-opus-5-5"  # the main one
EFFORT: Effort = "medium"


class OneModelRouter:
    """A ModelRouter. One model at one effort, and never a first look."""

    def route(self, step: RouteStep, facts: FilingFacts | None = None) -> Route | None:
        if step == "first_look":
            return None
        return Route(
            step=step,
            model=MODEL,
            effort=EFFORT,
            reason="Model routing is off, so one model does everything.",
        )


@dataclass(frozen=True)
class ScreeningRouter:
    """A ModelRouter that has a cheaper model look at long filings first."""

    screen_model: str
    screen_effort: Effort
    redo_effort: Effort
    min_tokens: int

    def route(self, step: RouteStep, facts: FilingFacts | None = None) -> Route | None:
        if step == "redo":
            return Route(
                step=step,
                model=MODEL,
                effort=self.redo_effort,
                reason="Part of it has to be done again, so the main model does it, with more "
                "effort.",
            )
        about = f"about {facts.tokens:,} tokens" if facts else "nobody has looked how long"
        is_long = facts is not None and facts.tokens >= self.min_tokens
        if step == "first_look":
            if facts is None or not is_long or facts.is_all_flagged:
                return None
            return Route(
                step=step,
                model=self.screen_model,
                effort=self.screen_effort,
                reason=f"A long filing, {about}. A cheaper model looks for passages that matter.",
            )
        if facts is None or facts.first_look is None:
            kind = (
                f"A long filing, {about}, and fixed rules point to every section of it"
                if is_long
                else f"A short filing, {about}"
            )
            reason = f"{kind}. The main model reads all of it."
        elif facts.first_look == "done":
            reason = "The main model reads what was passed on, and decides."
        else:
            reason = "The first look didn't work, so the main model reads all of it."
        return Route(step=step, model=MODEL, effort=EFFORT, reason=reason)


def router_of(settings: Settings) -> ModelRouter:
    if not settings.uses_model_routing:
        return OneModelRouter()
    return ScreeningRouter(
        screen_model=settings.screen_model,
        screen_effort=settings.screen_effort,
        redo_effort=settings.redo_effort,
        min_tokens=settings.screen_min_tokens,
    )
