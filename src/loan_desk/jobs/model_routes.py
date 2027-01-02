"""Which model has done which step of a job, why, and what it has used. Only reads."""

import datetime as dt
from collections.abc import Mapping, Sequence
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.ports import FirstLook, PassedOn, Route, RouteStep


class Used(BaseModel):
    """By one model that answered."""

    model_config = ConfigDict(frozen=True)

    model: str
    is_scripted: bool  # so nothing was paid, and the tokens are an estimate
    replies: int
    input_tokens: int  # read from a cache or written to it included
    output_tokens: int
    usd: Decimal


class RouteTaken(BaseModel):
    """One step that a model was given."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    run: int | None  # of the job. None for what nobody has recorded
    route: Route | None  # None for what was used before routes were recorded
    look: FirstLook | None  # what came of it, if the step is a first look
    passed_on: PassedOn | None
    used: tuple[Used, ...]
    taken_at: dt.datetime


class FirstLookNote(BaseModel):
    """For the people who rely on what came of a long filing. The agent was told to read only some
    of its sections."""

    model_config = ConfigDict(frozen=True)

    model: str
    sections_passed_on: tuple[str, ...]
    sections_left_out: tuple[str, ...]
    sections_gone: tuple[str, ...]  # that the full copy before it has
    compared_with: str | None

    def in_words(self) -> str:
        count = len(self.sections_passed_on)
        said = [
            f"This filing is long, so a cheaper model ({self.model}) and fixed rules picked the "
            f"{count} {'section' if count == 1 else 'sections'} that the agent was told to read.",
            f"Left out: {', '.join(self.sections_left_out)}."
            if self.sections_left_out
            else "None was left out.",
        ]
        if self.sections_gone:
            said.append(
                f"Not there any more, compared with {self.compared_with}: "
                f"{', '.join(self.sections_gone)}."
            )
        return " ".join(said)


async def routes_of(conn: AsyncConnection, job_id: UUID) -> Sequence[RouteTaken]:
    """The oldest first."""
    rows = await conn.execute(
        text(
            """
            WITH used AS (
              SELECT route_id, document_id, model, model_source = 'scripted' AS is_scripted,
                     min(started_at) AS began,
                     count(message_id) AS replies,
                     sum(input_tokens + cache_write_tokens + cache_read_tokens) AS input_tokens,
                     sum(output_tokens) AS output_tokens, sum(usd) AS usd
              FROM desk.model_usage WHERE job_id = :job_id
              GROUP BY route_id, document_id, model, is_scripted
            ), by_route AS (
              SELECT route_id, document_id, min(began) AS began,
                     jsonb_agg(jsonb_build_object(
                       'model', model, 'is_scripted', is_scripted, 'replies', replies,
                       'input_tokens', input_tokens, 'output_tokens', output_tokens,
                       'usd', usd::text) ORDER BY began, model
                     ) AS used
              FROM used GROUP BY route_id, document_id
            )
            SELECT coalesce(r.document_id, u.document_id) AS document_id, r.attempt AS run,
                   r.step, r.model, r.effort, r.reason, r.passed_on,
                   s.route_id AS look_id, s.fingerprint, s.section_ids, s.outcome, s.passages,
                   s.unread, s.problem,
                   coalesce(u.used, '[]') AS used, coalesce(r.taken_at, u.began) AS taken_at
            FROM (SELECT * FROM desk.model_routes WHERE job_id = :job_id) r
            LEFT JOIN desk.screenings s USING (route_id)
            FULL JOIN by_route u USING (route_id)
            ORDER BY taken_at, document_id
            """
        ),
        {"job_id": job_id},
    )
    return [
        RouteTaken(
            document_id=row["document_id"],
            run=row["run"],
            route=None if row["step"] is None else Route.model_validate(dict(row)),
            look=None if row["look_id"] is None else FirstLook.model_validate(dict(row)),
            passed_on=row["passed_on"],
            used=row["used"],
            taken_at=row["taken_at"],
        )
        for row in rows.mappings()
    ]


async def first_looks_of(conn: AsyncConnection, job_id: UUID) -> Mapping[str, FirstLookNote]:
    """By filing, for each that the main model has last gone through with a list of sections."""
    rows = await conn.execute(
        text(
            """
            SELECT DISTINCT ON (document_id) document_id, passed_on,
                   (SELECT model FROM desk.model_routes
                    WHERE job_id = r.job_id AND document_id = r.document_id
                      AND step = 'first_look' AND taken_at <= r.taken_at
                    ORDER BY taken_at DESC LIMIT 1) AS model
            FROM desk.model_routes r
            WHERE job_id = :job_id AND step = 'filing'
            ORDER BY document_id, taken_at DESC
            """
        ),
        {"job_id": job_id},
    )
    return {
        row["document_id"]: _note(row["model"], PassedOn.model_validate(row["passed_on"]))
        for row in rows.mappings()
        if row["passed_on"] is not None
    }


def _note(model: str, passed_on: PassedOn) -> FirstLookNote:
    return FirstLookNote(
        model=model,
        sections_passed_on=tuple(section.section_id for section in passed_on.sections),
        sections_left_out=passed_on.left_out,
        sections_gone=passed_on.gone,
        compared_with=passed_on.compared_with,
    )


STEP_NAMES: dict[RouteStep, str] = {
    "first_look": "First look",
    "filing": "Filing",
    "redo": "Done again",
}
