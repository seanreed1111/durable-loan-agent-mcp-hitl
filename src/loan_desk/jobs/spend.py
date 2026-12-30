"""What the model used, and the three limits on what it may cost.

Only the real Claude counts towards a limit. The free runs are recorded at the same prices, but
they cost nothing, so they never reach one.
"""

import calendar
import datetime as dt
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.ports import Clock, ModelUse
from loan_desk.settings import ModelSource, Settings

THAT_COST_MONEY: tuple[ModelSource, ...] = ("claude",)


class SpendLimitReached(Exception):
    """The next model call could cost more than somebody has allowed."""


async def record_use(
    conn: AsyncConnection, job_id: UUID, attempt: int, source: ModelSource, use: ModelUse
) -> None:
    """Safe to repeat for a reply, which has an id."""
    await conn.execute(
        text(
            """
            INSERT INTO desk.model_usage
              (job_id, message_id, document_id, attempt, model_source, model, started_at, seconds,
               input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, usd)
            VALUES
              (:job_id, :message_id, :document_id, :attempt, :source, :model, :started_at,
               :seconds, :input_tokens, :output_tokens, :cache_write_tokens, :cache_read_tokens,
               :usd)
            ON CONFLICT (job_id, message_id) DO NOTHING
            """
        ),
        {"job_id": job_id, "attempt": attempt, "source": source, **use.model_dump()},
    )


def period_start(now: dt.datetime, start_day: int) -> dt.datetime:
    """When the credit period that ``now`` is in began, in UTC."""

    def begins(year: int, month: int) -> dt.datetime:
        day = min(start_day, calendar.monthrange(year, month)[1])
        return dt.datetime(year, month, day, tzinfo=dt.UTC)

    now = now.astimezone(dt.UTC)
    this_month = begins(now.year, now.month)
    if this_month <= now:
        return this_month
    return begins(now.year - (now.month == 1), (now.month - 2) % 12 + 1)


@dataclass(frozen=True)
class _Spent:
    dearest_filing: Decimal
    job: Decimal
    period: Decimal


@dataclass(frozen=True)
class SpendLimits:
    usd_per_filing: Decimal
    usd_per_job: Decimal
    usd_per_credit_period: Decimal
    period_start_day: int
    model_source: ModelSource  # what the jobs run on now
    clock: Clock
    # Tests count the scripted model too, because it is the only one they have.
    counted_sources: Collection[ModelSource] = THAT_COST_MONEY

    @classmethod
    def of(cls, settings: Settings, clock: Clock) -> "SpendLimits":
        return cls(
            settings.max_usd_per_filing,
            settings.max_usd_per_job,
            settings.max_usd_per_credit_period,
            settings.credit_period_start_day,
            settings.model_source,
            clock,
        )

    async def check(self, conn: AsyncConnection, job_id: UUID) -> Decimal | None:
        """Raise SpendLimitReached if the job may not go on.

        Gives what a whole run may still cost, or None if this model costs nothing. The limit for
        one filing isn't in that amount, because a run covers all of them.
        """
        if self.model_source not in self.counted_sources:
            return None
        spent = await self._spent(conn, job_id)
        for used, limit, what, setting in (
            (spent.dearest_filing, self.usd_per_filing, "one filing", "FILING"),
            (spent.job, self.usd_per_job, "this job", "JOB"),
            (spent.period, self.usd_per_credit_period, "this credit period", "CREDIT_PERIOD"),
        ):
            if used >= limit:
                raise SpendLimitReached(
                    f"${used:.2f} is spent on {what}, and the limit is ${limit:.2f} "
                    f"(DESK_MAX_USD_PER_{setting})."
                )
        return min(self.usd_per_job - spent.job, self.usd_per_credit_period - spent.period)

    async def _spent(self, conn: AsyncConnection, job_id: UUID) -> _Spent:
        row = await conn.execute(
            text(
                """
                WITH counted AS (
                  SELECT job_id, document_id, started_at, usd FROM desk.model_usage
                  WHERE model_source = ANY(:sources)
                ), filings AS (
                  SELECT sum(usd) AS usd FROM counted WHERE job_id = :job_id GROUP BY document_id
                )
                SELECT coalesce((SELECT max(usd) FROM filings), 0) AS dearest_filing,
                       coalesce((SELECT sum(usd) FROM filings), 0) AS job,
                       coalesce((SELECT sum(usd) FROM counted WHERE started_at >= :since), 0)
                         AS period
                """
            ),
            {
                "sources": list(self.counted_sources),
                "job_id": job_id,
                "since": period_start(self.clock.now(), self.period_start_day),
            },
        )
        return _Spent(**row.mappings().one())
