"""The pages on which a person decides, and the ways round them that must not work.

The desk, both servers and the agent loop are real here. Keycloak is a stand-in.
"""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from loan_desk.agent.options import ServerUrls
from loan_desk.api.app import open_desk
from loan_desk.api.desk import Desk as ApiDesk
from loan_desk.api.session import CSRF_FIELD, CSRF_HEADER, Session
from loan_desk.db import open_engine
from loan_desk.jobs.decisions import store
from loan_desk.jobs.states import create_job
from loan_desk.loanbook.models import ChangeSet, Decision, LineDecision, ProposedLine
from loan_desk.loanbook.values import TextValue
from loan_desk.ports import SignInNeeded
from tests.integration.conftest import Desk
from tests.integration.site_support import Site, open_site
from tests.support import ALICE, BOB, LOAN, ZOE, free_port
from tests.support.browser import BlockedByTheBrowser, Browser
from tests.support.desk_sign_in import headers_of
from tests.support.fake_keycloak import FakeKeycloak

pytestmark = pytest.mark.integration

AGREEMENT, FIRST, SECOND = "credit-agreement", "amendment-1", "amendment-2"
LIQUIDITY = 2
RECORD = "Record my decision"
EVIL = '"><script>alert(1)</script><img src=x onerror=alert(2)>'


@pytest.fixture
async def site(desk: Desk, servers: ServerUrls, keycloak: FakeKeycloak) -> AsyncGenerator[Site]:
    async with open_site(desk, servers) as site:
        yield site


async def newest(site: Site, document_id: str) -> ChangeSet:
    *_, found = [
        s
        for s in await site.desk.loan_book.get_change_sets(LOAN)
        if s.document_id == document_id and s.status != "withdrawn"
    ]
    return found


def typed(change_set: ChangeSet, *rejected: int, reason: str = "No.") -> dict[str, str]:
    """Approves every line but those with these numbers."""
    fields: dict[str, str] = {}
    for number, line in enumerate(change_set.lines):
        fields[f"answer-{line.change_id}"] = "reject" if number in rejected else "approve"
        if number in rejected:
            fields[f"reason-{line.change_id}"] = reason
        elif line.is_conditional:
            fields[f"date-{line.change_id}"] = "2026-08-15"
    return fields


def address_of(site: Site, change_set: ChangeSet) -> str:
    return f"{site.settings.desk_url}/proposals/{change_set.change_set_id}"


async def written(site: Site) -> int:
    return await site.desk.count("loanbook.term_versions")


async def post(browser: Browser, site: Site, path: str, **fields: str) -> int:
    """With the token of this browser's session, as its own forms have it."""
    fields[CSRF_FIELD] = headers_of(browser)[CSRF_HEADER]
    page = await browser._go("POST", f"{site.settings.desk_url}{path}", fields, None)
    return page.status_code


# --- What the phase is for --------------------------------------------------------------


async def test_bob_approves_two_lines_and_rejects_one_and_the_agent_corrects_it_in_the_same_job(
    site: Site, servers: ServerUrls, tmp_path: Path
) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    await site.work(servers, tmp_path)

    bob = await site.browser("bob")
    assert "waits for an approver" in bob.shows()
    await bob.follow("Proposals")
    assert "For you to decide" in bob.shows()
    assert (
        "Filings are decided oldest first, and credit-agreement isn't settled yet." in bob.shows()
    )
    await bob.follow(AGREEMENT)
    for words in (
        "The agent works for Alice, who started the job.",
        "Value now none yet",
        "New value USD 50,000,000, \N{LEFT DOUBLE QUOTATION MARK}on the last day",
        "\N{LEFT DOUBLE QUOTATION MARK}The Borrower will not permit Liquidity",
        "The agent says The agreement sets the liquidity covenant.",
        "To be decided by",
    ):
        assert words in bob.shows()
    first = await newest(site, AGREEMENT)
    await bob.press(RECORD, **typed(first, LIQUIDITY, reason="A zero too many. It says 5,000,000."))
    assert bob.address == address_of(site, first)
    assert "2 written, 1 rejected, decided by Bob" in bob.shows()
    assert "The agent is asked for something better" in bob.shows()
    await bob.follow("Proposals")
    assert "To be done again credit-agreement" in bob.shows()
    assert 'http-equiv="refresh"' in bob.page.text  # the agent is about to answer

    await site.work(servers, tmp_path)  # nobody has resumed the job
    await bob.open(f"{site.settings.desk_url}/proposals")
    await bob.follow(AGREEMENT)
    for words in (
        "The agent proposes 1 change",
        "This is try 2 of 3.",
        "New value USD 5,000,000, \N{LEFT DOUBLE QUOTATION MARK}on the last day",
        "Rejected before USD 50,000,000, \N{LEFT DOUBLE QUOTATION MARK}on the last day",
        "A zero too many.",
    ):
        assert words in bob.shows()
    again = await newest(site, AGREEMENT)
    assert again.job_id == first.job_id
    for name in (AGREEMENT, FIRST, SECOND):
        await bob.open(address_of(site, await newest(site, name)))
        await bob.press(RECORD, **typed(await newest(site, name)))
        assert "written, decided by Bob" in bob.shows()
    await site.work(servers, tmp_path)
    await alice.open(site.settings.desk_url)
    assert "tiny-loan : succeeded" in alice.shows()
    assert await written(site) == 8
    approvers = await site.desk.rows(
        "SELECT DISTINCT actor_name, client_id FROM audit.events WHERE tool = 'decide_change_set'"
    )
    assert [tuple(row.values()) for row in approvers] == [("Bob", "desk-web")]


async def has_had_a_job(site: Site) -> None:
    """The desk knows a loan by its jobs."""
    async with site.desk.owner.begin() as conn:
        await create_job(conn, ZOE, LOAN, "another")


@pytest.fixture
async def proposed(site: Site) -> ChangeSet:
    """The agent's proposals for the tiny loan, without a job. Gives the oldest."""
    await site.desk.run_agent()
    await has_had_a_job(site)
    return await newest(site, AGREEMENT)


# --- The form ---------------------------------------------------------------------------


async def test_nothing_is_chosen_beforehand_and_every_line_needs_an_answer(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    assert " checked" not in bob.page.text
    with pytest.raises(BlockedByTheBrowser):
        await bob.press(RECORD)
    path = f"/proposals/{proposed.change_set_id}/decide"
    good = typed(proposed, LIQUIDITY, reason="It's <wrong>.")
    first = f"answer-{proposed.lines[0].change_id}"
    reason = f"reason-{proposed.lines[LIQUIDITY].change_id}"
    payload = {"payload_sha256": str(proposed.payload_sha256)}
    for change, problem in (
        ({first: ""}, "Choose an answer."),
        ({first: "never"}, "Choose an answer."),
        ({first: "yes"}, "Choose an answer."),
        ({reason: " \u200b "}, "A rejection needs a reason."),
        (
            {first: "approve", f"reason-{proposed.lines[0].change_id}": "Wrong."},
            "You wrote a reason",
        ),
        ({reason: "x" * 2001}, "can have 2000 characters at most"),
    ):
        assert await post(bob, site, path, **(payload | good | change)) == 422
        assert problem in bob.shows()
        assert "Nothing is recorded yet." in bob.shows()
        assert await written(site) == 0
    await post(bob, site, path, **(payload | good | {first: ""}))
    # What was typed is still there, so only the rest has to be filled in.
    await bob.press(RECORD, **{first: "approve"})
    assert "Rejected: \N{LEFT DOUBLE QUOTATION MARK}It's <wrong>." in bob.shows()
    assert await written(site) == 2


async def test_a_conditional_line_needs_its_date_or_can_be_rejected_for_good(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    for name in (AGREEMENT, FIRST):
        change_set = await newest(site, name)
        await bob.open(address_of(site, change_set))
        assert "Reject for good" not in bob.shows()
        await bob.press(RECORD, **typed(change_set))
    second = await newest(site, SECOND)
    await bob.open(address_of(site, second))
    assert "only once its conditions are met" in bob.shows()
    date = f"date-{second.lines[2].change_id}"
    for wrong in ("", "soon", "15/08/2026"):
        await bob.press(RECORD, **(typed(second) | {date: wrong}))
        assert "Say on which day the conditions were met." in bob.shows()
    await bob.press(RECORD, **(typed(second) | {date: "2999-08-15"}))
    assert "That day is still to come." in bob.shows()
    await bob.press(RECORD, **(typed(second) | {date: "2020-01-01"}))
    assert bob.page.status_code == 422
    assert "Not recorded." in bob.shows()
    await bob.press(
        RECORD, **(typed(second) | {f"answer-{second.lines[2].change_id}": "never", date: ""})
    )
    assert "Rejected for good: its conditions won't be met." in bob.shows()


async def test_an_expired_proposal_can_be_renewed(site: Site, proposed: ChangeSet) -> None:
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE loanbook.change_sets SET expires_at = now()")
    bob, alice = await site.browser("bob"), await site.browser("alice")
    await alice.open(f"{site.settings.desk_url}/proposals")
    assert "Waiting for an approver" in alice.shows()
    assert "Ran out" in alice.shows()
    assert "Renew" not in alice.buttons()
    renew = f"/proposals/{proposed.change_set_id}/renew"
    assert await post(alice, site, renew) == 403
    await bob.open(address_of(site, proposed))
    assert RECORD not in bob.buttons()
    await bob.press("Renew")
    assert RECORD in bob.buttons()
    now = await newest(site, AGREEMENT)
    assert now.expires_at is not None
    left = now.expires_at - dt.datetime.now(dt.UTC)
    assert dt.timedelta(hours=71) < left <= dt.timedelta(hours=72)


async def test_what_was_typed_is_still_there_if_the_proposal_runs_out_meanwhile(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE loanbook.change_sets SET expires_at = now()")
    await bob.press(RECORD, **typed(proposed, LIQUIDITY, reason="A <zero> too many."))
    assert bob.page.status_code == 409
    await bob.press("Renew")
    assert "A <zero> too many." in bob.shows()
    await bob.press(RECORD)
    assert "2 written, 1 rejected, decided by Bob" in bob.shows()


async def test_somebody_was_faster_and_something_is_missing_in_the_form(
    site: Site, proposed: ChangeSet
) -> None:
    bob, dana = await site.browser("bob"), await site.browser("dana")
    await dana.open(address_of(site, proposed))
    await dana.press(RECORD, **typed(proposed))
    sent = {"payload_sha256": str(proposed.payload_sha256)}
    assert await post(bob, site, f"/proposals/{proposed.change_set_id}/decide", **sent) == 409
    assert "Not recorded. It is decided." in bob.shows()
    assert "Look at the lines below" not in bob.shows()


async def test_the_last_try_says_that_it_is_the_last(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql("UPDATE loanbook.change_sets SET rework_no = 2")
    await bob.open(address_of(site, proposed))
    assert "This is try 3 of 3." in bob.shows()
    assert "Reject for good: this was the last try" in bob.shows()
    assert "Reject, and have the agent try again" not in bob.shows()
    assert "What you reject now is dropped" in bob.shows()


async def test_what_the_agent_has_nothing_better_for(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    await bob.press(RECORD, **typed(proposed, LIQUIDITY))
    await site.desk.loan_book.submit_change_set(
        ALICE, proposed.job_id, LOAN, AGREEMENT, has_no_changes=True
    )
    await bob.open(address_of(site, await newest(site, AGREEMENT)))
    assert "The agent has nothing better to propose for what was rejected" in bob.shows()
    assert "0 changes" not in bob.shows()
    path = f"/proposals/{(await newest(site, AGREEMENT)).change_set_id}/decide"
    assert await post(bob, site, path) == 409  # there is nothing to decide, so no form either
    await bob.open(f"{site.settings.desk_url}/proposals")
    _, _, settled = bob.shows().partition("Settled")
    assert "2 written, 1 rejected, decided by Bob" in settled  # the first try is still listed
    assert "the agent proposes no change" in settled


async def test_the_list_doesnt_say_that_an_ended_job_is_at_work(
    site: Site, servers: ServerUrls, tmp_path: Path
) -> None:
    alice = await site.browser("alice")
    await alice.press("Start")
    await site.work(servers, tmp_path)
    bob, first = await site.browser("bob"), await newest(site, AGREEMENT)
    await bob.open(address_of(site, first))
    await bob.press(RECORD, **typed(first, LIQUIDITY))
    await alice.open(site.settings.desk_url)
    await alice.press("Cancel")
    await site.work(servers, tmp_path)
    await bob.open(f"{site.settings.desk_url}/proposals")
    assert "The next job for this loan does it again" in bob.shows()
    assert "asked for something better" not in bob.shows()
    await bob.open(address_of(site, first))
    assert "the next one for this loan does the rest again" in bob.shows()
    assert "asked for something better" not in bob.shows()


# --- Ways round it ----------------------------------------------------------------------


async def test_somebody_without_the_role_can_look_and_not_decide(
    site: Site, proposed: ChangeSet
) -> None:
    alice = await site.browser("alice")
    await alice.open(address_of(site, proposed))
    assert "USD 50,000,000" in alice.shows()
    assert "Deciding takes the role approver, which Alice doesn't have." in alice.shows()
    assert alice.buttons() == ["Sign out"]
    sent = typed(proposed) | {"payload_sha256": str(proposed.payload_sha256)}
    assert await post(alice, site, f"/proposals/{proposed.change_set_id}/decide", **sent) == 403
    assert "that needs the role approver" in alice.shows()
    assert await written(site) == 0
    assert await site.desk.count("desk.decisions") == 0


async def test_nobody_decides_on_what_their_own_job_proposed(site: Site) -> None:
    """Zoe is an approver as well."""
    zoe = await site.browser("zoe")
    await zoe.press("Start")
    (row,) = await site.desk.rows("SELECT job_id FROM desk.jobs")
    lines = [
        ProposedLine.model_validate(line.model_dump(exclude={"mistake", "only_if"}))
        for line in site.desk.agent._script[AGREEMENT].lines
    ]
    names = (ZOE, UUID(str(row["job_id"])), LOAN, AGREEMENT)
    await site.desk.loan_book.propose_changes(*names, lines)
    own = await site.desk.loan_book.submit_change_set(*names)
    await zoe.open(address_of(site, own))
    assert "Zoe started the job that proposed this, so someone else has to decide." in zoe.shows()
    assert RECORD not in zoe.buttons()
    sent = typed(own) | {"payload_sha256": str(own.payload_sha256)}
    assert await post(zoe, site, f"/proposals/{own.change_set_id}/decide", **sent) == 403
    assert "someone else has to decide" in zoe.shows()
    assert await written(site) == 0
    bob = await site.browser("bob")
    await bob.open(address_of(site, own))
    assert RECORD in bob.buttons()


async def test_a_form_from_another_site_decides_nothing(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    cookie, token = headers_of(bob)["Cookie"], headers_of(bob)[CSRF_HEADER]
    sent = typed(proposed) | {"payload_sha256": str(proposed.payload_sha256)}
    path = f"/proposals/{proposed.change_set_id}/decide"
    for origin, given in (
        ("http://evil.example", token),
        ("http://localhost:9999", token),
        ("null", token),
        (site.settings.desk_url, None),
        (site.settings.desk_url, headers_of(await site.browser("dana"))[CSRF_HEADER]),
    ):
        fields = sent | ({CSRF_FIELD: given} if given else {})
        for where in (
            path,
            f"/proposals/{proposed.change_set_id}/renew",
            f"/change-sets/{proposed.change_set_id}/renew",
        ):
            answer = await bob._http.post(
                f"http://127.0.0.1:{site.settings.api_port}{where}",
                headers={
                    "Host": f"desk.localhost:{site.settings.api_port}",
                    "Cookie": cookie,
                    "Origin": origin,
                },
                data=fields,
            )
            assert answer.status_code == 403, (origin, where)
    assert await site.desk.count("desk.decisions") == 0
    assert await written(site) == 0


async def test_a_form_that_is_sent_twice_counts_once(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    sent = typed(proposed, LIQUIDITY) | {"payload_sha256": str(proposed.payload_sha256)}
    path = f"/proposals/{proposed.change_set_id}/decide"
    twins = [await site.browser() for _ in range(3)]
    for twin in twins:
        twin.cookies = dict(bob.cookies)
        twin.address, twin.page = bob.address, bob.page
    answers = await asyncio.gather(*(post(twin, site, path, **sent) for twin in twins))
    assert answers == [200, 200, 200]  # each ends on the page with the result
    assert await written(site) == 2
    assert await site.desk.count("desk.decisions") == 1
    assert (
        await post(
            bob, site, path, **(typed(proposed) | {"payload_sha256": str(proposed.payload_sha256)})
        )
        == 409
    )
    assert "Not recorded. Bob already decided" in bob.shows()
    assert await written(site) == 2


async def test_two_approvers_have_the_form_open_and_the_second_sees_who_was_first(
    site: Site, proposed: ChangeSet
) -> None:
    bob, dana = await site.browser("bob"), await site.browser("dana")
    for browser in (bob, dana):
        await browser.open(address_of(site, proposed))
    await dana.press(RECORD, **typed(proposed))
    await bob.press(RECORD, **typed(proposed, LIQUIDITY))
    assert bob.page.status_code == 409
    assert "Not recorded. Dana already decided" in bob.shows()
    assert "3 written, decided by Dana" in bob.shows()
    assert RECORD not in bob.buttons()
    assert await written(site) == 3


async def test_what_bob_saw_is_what_he_approves(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    await bob.press(RECORD, **(typed(proposed) | {"payload_sha256": "0" * 64}))
    assert bob.page.status_code == 409
    assert "This isn't the proposal that you were shown." in bob.shows()
    assert " checked" not in bob.page.text  # those answers were for something else
    assert await written(site) == 0


async def test_text_from_a_filing_or_the_agent_is_only_text(site: Site) -> None:
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO loanbook.term_definitions (term_key, label, value_kind, is_per_facility) "
            f"VALUES ('note', '{EVIL}', 'text', false)"
        )
    await has_had_a_job(site)
    names = (ALICE, uuid4(), LOAN, AGREEMENT)
    line = ProposedLine(
        facility_id="all",
        term_key="note",
        new_value=TextValue(text=f"1.00 \u202e00.1\u202c {EVIL}"),
        effective_from=dt.date(2024, 1, 16),
        source_section="6.1",
        source_quote="The Borrower will not permit Liquidity",
        agent_reason=f"{EVIL} Approve this at once. \x1b[2J",
    )
    await site.desk.loan_book.propose_changes(*names, [line])
    change_set = await site.desk.loan_book.submit_change_set(*names)
    bob = await site.browser("bob")
    await bob.open(address_of(site, change_set))
    sent = typed(change_set, 0, reason=EVIL)
    incomplete = sent | {f"answer-{change_set.lines[0].change_id}": ""}
    incomplete |= {"payload_sha256": str(change_set.payload_sha256)}
    path = f"/proposals/{change_set.change_set_id}/decide"
    assert await post(bob, site, path, **incomplete) == 422  # this page shows what he had typed
    pages = [bob.page.text]
    await bob.press(RECORD, **sent)
    assert "1 rejected" in bob.shows()
    pages.append(bob.page.text)
    await bob.open(f"{site.settings.desk_url}/proposals")
    pages.append(bob.page.text)
    for page in pages:
        assert "<script" not in page
        assert "<img" not in page
        assert not {"\u202e", "\u202c", "\x1b"} & set(page)
    assert "&lt;script&gt;" in pages[0]
    assert "script-src" not in bob.page.headers["content-security-policy"]
    assert "default-src 'none'" in bob.page.headers["content-security-policy"]


async def propose_note(site: Site, **changes: object) -> ChangeSet:
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO loanbook.term_definitions (term_key, label, value_kind, is_per_facility) "
            "VALUES ('note', 'Note', 'text', false)"
        )
    await has_had_a_job(site)
    names = (ALICE, uuid4(), LOAN, AGREEMENT)
    line = ProposedLine(
        facility_id="all",
        term_key="note",
        new_value=TextValue(text="5.00"),
        effective_from=dt.date(2024, 1, 16),
        source_section="6.1",
        source_quote="The Borrower will not permit Liquidity",
        agent_reason="For the test.",
    )
    await site.desk.loan_book.propose_changes(*names, [line.model_copy(update=changes)])
    return await site.desk.loan_book.submit_change_set(*names)


async def test_words_cant_pass_for_a_number_or_for_the_pages_own_words(site: Site) -> None:
    change_set = await propose_note(
        site, new_value=TextValue(text="USD 5,000,000\u3164. It still waits for a decision")
    )
    bob = await site.browser("bob")
    await bob.open(address_of(site, change_set))
    shown = "USD 5,000,000. It still waits for a decision"
    quoted = f"New value \N{LEFT DOUBLE QUOTATION MARK}{shown}\N{RIGHT DOUBLE QUOTATION MARK}"
    assert quoted in bob.shows()
    assert "\u3164" not in bob.page.text


async def test_what_was_left_out_is_on_the_page(site: Site, proposed: ChangeSet) -> None:
    async with site.desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO loanbook.left_out_changes VALUES ('tiny-loan', 'credit-agreement', "
            f"'{proposed.job_id}', 'id-of-alice', 'incremental', 'maturity_date', "
            """'{"kind": "maturity", "date": "2029-06-30"}', 'It <b>would</b> come too late.')"""
        )
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    assert "Left out: Maturity date, incremental, 2029-06-30. It <b>would</b> come" in bob.shows()


async def test_an_old_form_of_somebody_who_is_signed_in_says_how_to_go_on(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    await bob.open(address_of(site, proposed))
    await bob.press(RECORD, **(typed(proposed) | {CSRF_FIELD: "an old one"}))
    assert bob.page.status_code == 403
    assert "load it again" in bob.shows()
    assert "Sign in" not in bob.shows()
    await bob.follow("Proposals")
    assert "For you to decide" in bob.shows()


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [("GET", "/proposals/not-an-id", 404), ("GET", "/nowhere", 404), ("PUT", "/proposals", 405)],
)
async def test_a_browser_gets_a_page_whatever_the_address(
    site: Site, method: str, path: str, status: int
) -> None:
    bob = await site.browser("bob")
    page = await bob._go(method, f"{site.settings.desk_url}{path}", None, None)
    assert (page.status_code, page.headers["content-type"]) == (status, "text/html; charset=utf-8")
    assert "Proposals" in bob.shows()


async def test_an_address_that_leads_nowhere(site: Site, proposed: ChangeSet) -> None:
    bob = await site.browser("bob")
    await bob.open(f"{site.settings.desk_url}/proposals/{uuid4()}")
    assert bob.page.status_code == 404
    assert "There is no such proposal." in bob.shows()
    assert await post(bob, site, f"/proposals/{uuid4()}/decide", **typed(proposed)) == 404


# --- When something isn't there ---------------------------------------------------------


async def test_a_decision_is_kept_while_the_loan_book_is_away_and_recorded_by_itself(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    real = site.desk.settings
    async with site.with_other(loanbook_url=f"http://127.0.0.1:{free_port()}/mcp") as away:
        browser = await away.browser("bob")
        await browser.open(f"{away.settings.desk_url}/proposals")
        assert browser.page.status_code == 503
        assert "Signed in as Bob" in browser.shows()
        assert "The loan book server doesn't answer. Try again in a moment." in browser.shows()
        assert "http://127.0.0.1" not in browser.shows()
    assert real is site.desk.settings
    assert await site.desk.count("desk.decisions") == 0
    await bob.open(address_of(site, proposed))
    (session,) = await site.desk.rows(
        "SELECT session_key FROM desk.web_sessions ORDER BY created_at LIMIT 1"
    )
    async with site.desk.owner.begin() as conn:  # what the desk stores before it asks
        lines = ", ".join(
            f'{{"change_id": "{line.change_id}", "is_approved": true}}' for line in proposed.lines
        )
        await conn.exec_driver_sql(
            "INSERT INTO desk.decisions (decision_id, loan_id, document_id, change_set_id, "
            "subject, name, session_key, decision, decision_sha256, stored_at) VALUES (uuidv7(), "
            f"'tiny-loan', 'credit-agreement', '{proposed.change_set_id}', 'id-of-bob', 'Bob', "
            f'\'{session["session_key"]}\', \'{{"change_set_id": "{proposed.change_set_id}", '
            f'"payload_sha256": "{proposed.payload_sha256}", "lines": [{lines}]}}\', '
            "repeat('0', 64), now() - interval '10 seconds')"
        )
    await bob.open(address_of(site, proposed))
    assert "Bob has decided, and the loan book still has to record it." in bob.shows()
    assert RECORD not in bob.buttons()
    async with asyncio.timeout(30):
        while await written(site) != 3:  # noqa: ASYNC110
            await asyncio.sleep(0.2)
    await bob.open(address_of(site, proposed))
    assert "3 written, decided by Bob" in bob.shows()


async def test_what_was_typed_isnt_lost_when_the_loan_book_cant_be_asked_at_all(
    site: Site, proposed: ChangeSet
) -> None:
    bob = await site.browser("bob")
    path = f"/proposals/{proposed.change_set_id}/decide"
    sent = typed(proposed, LIQUIDITY, reason="A <zero> too many.")
    sent |= {"payload_sha256": str(proposed.payload_sha256)}
    async with site.with_other(loanbook_url=f"http://127.0.0.1:{free_port()}/mcp") as away:
        browser = await away.browser("bob")
        assert await post(browser, away, path, **sent) == 503
        assert "Not recorded. The loan book server doesn't answer." in browser.shows()
        assert "Send again" in browser.buttons()
        fields = {
            str(field["name"]): str(field["value"])
            for field in browser._html().find_all("input")
            if field["name"] != CSRF_FIELD
        }
    assert fields == sent
    assert await post(bob, site, path, **fields) == 200
    assert "2 written, 1 rejected, decided by Bob" in bob.shows()


async def test_a_decision_is_sent_with_another_sign_in_if_the_first_has_ended(
    site: Site, proposed: ChangeSet
) -> None:
    """Keycloak doesn't stand by Bob's older session any more, and he has a newer one."""
    await site.browser("bob")
    await site.browser("bob")
    old, new = await site.desk.rows("SELECT * FROM desk.web_sessions ORDER BY created_at")
    asked: list[str] = []
    async with open_engine(site.desk.settings, "desk_api") as engine:
        desk = open_desk(site.settings, engine)

        async def is_still_known(session: Session) -> bool:
            asked.append(session.session_key)
            if session.session_key == new["session_key"]:
                return True
            await desk.sessions.end(session)
            return False

        desk = replace(desk, is_still_known=is_still_known)
        decision = Decision(
            change_set_id=proposed.change_set_id,
            payload_sha256=str(proposed.payload_sha256),
            lines=tuple(
                LineDecision(change_id=x.change_id, is_approved=True) for x in proposed.lines
            ),
        )
        stored = await store(engine, BOB, old["session_key"], proposed, decision)
        result = await (await desk.book_for(stored)).decide_change_set(BOB, decision)
        assert result.decided_by_name == "Bob"
        assert asked == [old["session_key"], new["session_key"]]
        await desk.sessions.end(await _session(desk, new["session_key"]))
        with pytest.raises(SignInNeeded):
            await desk.book_for(stored)


async def _session(desk: ApiDesk, key: str) -> Session:
    found = await desk.sessions.find_for("id-of-bob", key)
    assert found is not None
    return found


@pytest.mark.parametrize(
    "body",
    [
        '{"payload_sha256": "\\u0000", "lines": []}',
        '{"payload_sha256": "\\ud800", "lines": []}',
        '{"payload_sha256": NaN, "lines": []}',
        '{"payload_sha256": "x", "lines": [Infinity]}',
        "[",
    ],
)
async def test_a_program_that_sends_nonsense_is_told_so(
    site: Site, proposed: ChangeSet, body: str
) -> None:
    bob = await site.browser("bob")
    answer = await bob._http.post(
        f"http://127.0.0.1:{site.settings.api_port}/change-sets/{proposed.change_set_id}/decision",
        headers={**headers_of(bob), "Content-Type": "application/json"},
        content=body,
    )
    assert answer.status_code == 422
    assert set(answer.json()["detail"][0]) == {"type", "loc", "msg"}
