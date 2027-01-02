"""What `desk usage show` prints: each step of a job with its model and the reason, what it used,
and how many of the changes the program's flags point to by themselves.

Names can come from a filing, so everything goes through ``printable``.
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from loan_desk.db import open_engine
from loan_desk.demo import count, field
from loan_desk.filings.quotes import find_quote
from loan_desk.filings.store import PostgresFilingStore
from loan_desk.jobs.model_routes import STEP_NAMES, RouteTaken, Used, routes_of
from loan_desk.jobs.states import Job, NoSuchJob, find_job
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import ChangeSet, Refused
from loan_desk.mcp_servers.serving import open_loan_book
from loan_desk.printable import printable
from loan_desk.settings import Settings

Say = Callable[[str], None]
SAME_AUTHOR = (
    "The invented loans of this project and these flags have the same author. So for them this "
    "figure only shows that the flags work, and says nothing about real filings."
)
_MOST_IDS = 12  # of those that were read. What was left out is always named in full


@dataclass(frozen=True)
class Caught:
    """What the flags alone point to, without any model."""

    changes: int
    flagged_changes: int
    facilities: int
    flagged_facilities: int
    missed: Sequence[str]  # in words


@dataclass(frozen=True)
class JobUsage:
    job: Job
    routes: Sequence[RouteTaken]
    caught: Caught


async def usage_of(settings: Settings, job_id: UUID) -> JobUsage:
    """Raises Refused if there is no such job."""
    async with open_engine(settings, "desk_api") as desk, desk.connect() as conn:
        try:
            job = await find_job(conn, job_id)
        except NoSuchJob as unknown:
            raise Refused("not_found", str(unknown)) from None
        routes = await routes_of(conn, job_id)
    async with open_loan_book(settings) as book, open_engine(settings, "filings_app") as engine:
        everything = await book.get_change_sets(job.loan_id)
        terms = (await book.get_tracked_terms(job.loan_id)).terms
        own = [
            change_set
            for change_set in rules.latest(everything)
            if (change_set.job_id, change_set.proposed_by) == (job_id, job.started_by)
            and change_set.status != "draft"
        ]
        store = PostgresFilingStore(engine)
        flagged: dict[str, set[str]] = {}
        places: dict[str, Mapping[str, str]] = {}
        for change_set in own:
            name = change_set.document_id
            flags = await store.flag_sections(job.loan_id, name, terms)
            flagged[name] = {s.section_id for s in flags.sections if s.flags}
            if change_set.facilities:
                sections = await store.list_sections(job.loan_id, name)
                places[name] = {
                    facility.facility_id: next(
                        (s.section_id for s in sections if find_quote(s, facility.source_quote)),
                        "",
                    )
                    for facility in change_set.facilities
                }
    return JobUsage(job, routes, caught_by(own, flagged, places))


def caught_by(
    own: Sequence[ChangeSet],
    flagged: Mapping[str, set[str]],
    places: Mapping[str, Mapping[str, str]],
) -> Caught:
    """``places`` has the section of each new facility's quote, by filing."""
    changes = flagged_changes = facilities = flagged_facilities = 0
    missed: list[str] = []
    for change_set in sorted(own, key=lambda s: s.document_order):
        name = change_set.document_id
        for line in change_set.lines:
            changes += 1
            if line.source_section in flagged[name]:
                flagged_changes += 1
            else:
                missed.append(f"{name}, section {line.source_section}: {line.term_label}")
        for facility in change_set.facilities:
            facilities += 1
            section_id = places[name][facility.facility_id]
            if section_id in flagged[name]:
                flagged_facilities += 1
            else:
                missed.append(f"{name}, section {section_id}: new facility {facility.name}")
    return Caught(changes, flagged_changes, facilities, flagged_facilities, missed)


def show_usage(usage: JobUsage, say: Say) -> None:
    job = usage.job
    who = printable(job.started_by_name)
    say(f"Job {job.job_id} for {printable(job.loan_id)}, started by {who}")
    if not usage.routes:
        say("No model has worked on it yet.")
        return
    documents = list(dict.fromkeys(taken.document_id for taken in usage.routes))
    for document_id in documents:
        say("")
        say(f"  {printable(document_id)}")
        for taken in usage.routes:
            if taken.document_id == document_id:
                _show_step(taken, say)
    say("")
    say("  In all")
    total: dict[str, list[Used]] = {}
    for taken in usage.routes:
        for used in taken.used:
            total.setdefault(used.model, []).append(used)
    for model, parts in total.items():
        say(f"    {printable(model)}")
        say(field("", _amount(parts)))
    say(field("Costs", "At the API's prices."))
    if any(used.is_scripted for taken in usage.routes for used in taken.used):
        say(
            field(
                "",
                "A script played the model, so nothing was paid. Its tokens are an estimate that "
                "leaves out caching, so don't compare these costs.",
            )
        )
    _show_caught(usage.caught, say)


def _show_step(taken: RouteTaken, say: Say) -> None:
    route = taken.route
    if route is None:
        models = ", ".join(used.model for used in taken.used)
        say(field("Not recorded", f"{models}, {_amount(taken.used)}"))
        say(
            field("", "This is from before phase 13, which began to keep the model and the reason.")
        )
        return
    run = f" (run {taken.run})" if taken.run and taken.run > 1 else ""
    say(
        field(
            STEP_NAMES[route.step],
            f"{route.model} at {route.effort} effort{run}, {_amount(taken.used)}",
        )
    )
    say(field("", route.reason))
    others = [used.model for used in taken.used if not used.model.startswith(route.model)]
    if others:
        say(field("", f"Another model answered: {', '.join(others)}."))
    look, passed_on = taken.look, taken.passed_on
    if look is not None:
        looked_at = f"It was given {count(len(look.section_ids), 'section')}"
        if look.outcome == "reported":
            found = Counter(passage.section_id for passage in look.passages)
            unread = f", and didn't read all of {len(look.unread)}" if look.unread else ""
            say(field("", f"{looked_at}{unread}. It points to {_ids(list(found)) or 'none'}."))
        elif look.outcome in ("failed", "stopped"):
            say(field("", f"{looked_at}, and it {look.outcome}: {look.problem}"))
        else:
            say(field("", f"{looked_at}, and was cut off or is still at it."))
    if passed_on is not None:
        sections = [section.section_id for section in passed_on.sections]
        by_flags = sum(bool(section.flags) for section in passed_on.sections)
        say(
            field(
                "",
                f"Told to read {count(len(sections), 'section')}, {by_flags} of them because of "
                f"the program's flags: {_ids(sections) or 'none'}.",
            )
        )
        say(field("", f"Left out: {', '.join(passed_on.left_out) or 'none'}."))
        if passed_on.gone:
            say(field("", f"Gone since {passed_on.compared_with}: {', '.join(passed_on.gone)}."))


def _show_caught(caught: Caught, say: Say) -> None:
    say("")
    say("  What the program's flags catch alone, without a model")
    if not caught.changes and not caught.facilities:
        say("    Nothing is proposed yet.")
        return
    say(field("Changes", f"{caught.flagged_changes} of {caught.changes}"))
    if caught.facilities:
        say(field("Facilities", f"{caught.flagged_facilities} of {caught.facilities}"))
    for missed in caught.missed:
        say(field("Not flagged", missed))
    say(field("Keep in mind", SAME_AUTHOR))


def _amount(used: Sequence[Used]) -> str:
    if not used:
        return "no reply"
    usd = sum((each.usd for each in used), Decimal(0))
    replies = sum(each.replies for each in used)
    return (
        f"{replies} {'reply' if replies == 1 else 'replies'}, "
        f"{sum(each.input_tokens for each in used):,} tokens in and "
        f"{sum(each.output_tokens for each in used):,} out, ${usd:.4f}"
    )


def _ids(section_ids: Sequence[str]) -> str:
    shown = ", ".join(section_ids[:_MOST_IDS])
    more = len(section_ids) - _MOST_IDS
    return f"{shown} and {more} more" if more > 0 else shown
