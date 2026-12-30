import datetime as dt

from loan_desk.api.jobs import progress
from loan_desk.jobs.events import EventKind, JobEvent


def _events(*events: tuple[EventKind, str | None]) -> list[JobEvent]:
    return [
        JobEvent(
            event_no=number,
            at=dt.datetime(2026, 12, 29, tzinfo=dt.UTC),
            kind=kind,
            details={"document_id": document_id, "changes": 2} if document_id else {},
        )
        for number, (kind, document_id) in enumerate(events, 1)
    ]


def test_progress_shows_the_latest_run_that_got_to_a_filing() -> None:
    first_run: list[tuple[EventKind, str | None]] = [
        ("queued", None),
        ("running", None),
        ("filing_started", "a1"),
        ("filing_submitted", "a1"),
        ("filing_started", "a2"),
        ("failed", None),
    ]
    shown = progress(_events(*first_run))
    assert [(f.document_id, f.state) for f in shown] == [("a1", "submitted"), ("a2", "started")]
    # A run that found nothing left to do says nothing about filings, so the last one stands.
    assert progress(_events(*first_run, ("queued", None), ("running", None))) == shown
    again = progress(_events(*first_run, ("running", None), ("filing_started", "a1")))
    assert [(f.document_id, f.state) for f in again] == [("a1", "started")]
    assert progress(_events(("queued", None))) == []
