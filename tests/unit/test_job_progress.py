from loan_desk.api.jobs import progress
from loan_desk.ports import Step


def test_progress_tells_a_filing_that_was_never_begun_from_one_that_was_cut_off() -> None:
    steps = [
        Step(document_id="a1", state="done", attempts=1, changes=2),
        Step(document_id="a2", state="running", attempts=1),
        Step(document_id="a3", state="pending", attempts=2, problem="It lost its way."),
        Step(document_id="a4", state="pending"),
    ]
    shown = [progress(step) for step in steps]
    assert [f.state for f in shown] == ["submitted", "started", "started", "not_started"]
    assert [f.changes for f in shown] == [2, None, None, None]
    assert (shown[2].attempts, shown[2].problem) == (2, "It lost its way.")
