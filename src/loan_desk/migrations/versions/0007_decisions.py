"""What people decide, kept until the loan book has recorded it, and the rules around a redo.

Revision ID: 0007
Revises: 0006

``desk.decisions`` holds what an approver sent, from before the loan book is asked. If the job API
dies in the middle, the next one finds it there and finishes it.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE desk.decisions (
  decision_id uuid PRIMARY KEY,
  loan_id text NOT NULL,
  document_id text NOT NULL,
  change_set_id uuid NOT NULL,                 -- in the loan book, which this role can't see
  job_id uuid REFERENCES desk.jobs,            -- NULL if the proposal isn't of a job of the desk
  subject text NOT NULL,                       -- who decided, as the loan book knows them
  name text NOT NULL,
  session_key text NOT NULL,                   -- whose sign-in the loan book is asked with
  decision jsonb NOT NULL,
  decision_sha256 text NOT NULL,               -- makes the same form sent twice one decision
  stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  outcome text CHECK (outcome IN ('recorded','refused')),  -- NULL until the loan book answered
  problem text,                                -- why it was refused, or what it waits for
  refusal_code text,                           -- the loan book's, if it was the loan book
  failing_since timestamptz,                   -- while the loan book answers with an error
  settled_at timestamptz,
  CHECK ((outcome IS NULL) = (settled_at IS NULL)),
  CHECK (outcome IS DISTINCT FROM 'refused' OR problem IS NOT NULL)
);
CREATE UNIQUE INDEX one_open_decision_per_person ON desk.decisions (change_set_id, subject)
  WHERE outcome IS NULL;
CREATE INDEX decisions_by_loan ON desk.decisions (loan_id, settled_at);

-- What a job couldn't propose, because the term had been changed on a later day by then.
CREATE TABLE loanbook.left_out_changes (
  loan_id text NOT NULL REFERENCES loanbook.loans,
  document_id text NOT NULL,
  job_id uuid NOT NULL,
  proposed_by text NOT NULL,
  facility_id text NOT NULL,
  term_key text NOT NULL REFERENCES loanbook.term_definitions,
  new_value jsonb NOT NULL,
  reason text NOT NULL,
  PRIMARY KEY (proposed_by, job_id, document_id, facility_id, term_key)
);

ALTER TABLE loanbook.proposed_changes
  ADD COLUMN carried_from uuid REFERENCES loanbook.proposed_changes;
  -- The line that this one is a copy of, from an earlier revision. What builds on that one still
  -- does. It always names the first one, never a copy.
"""

# The worker only needs to know that there was a decision, not what it was.
GRANTS = """
GRANT SELECT, INSERT, UPDATE (outcome, problem, refusal_code, failing_since, settled_at)
  ON desk.decisions TO desk_api;
GRANT SELECT (loan_id, outcome, settled_at) ON desk.decisions TO desk_worker;
GRANT SELECT, INSERT, UPDATE (new_value, reason) ON loanbook.left_out_changes TO loanbook_app;
"""

# Proposals run out from now on. Those that wait already get the usual three days from today.
OPEN_PROPOSALS = """
UPDATE loanbook.change_sets SET expires_at = now() + interval '72 hours' WHERE status = 'pending';
ALTER TABLE loanbook.change_sets
  ADD CONSTRAINT what_waits_runs_out CHECK (status <> 'pending' OR expires_at IS NOT NULL);
"""

# Until now a filing counted as open if everything in its proposal was rejected, and the next job
# tried again. Now that is what an open redo says. Not if a later filing has written each of those
# terms since: an earlier value can't be written after that.
REJECTED_FILINGS = """
UPDATE loanbook.change_sets s SET redo_status = 'open'
WHERE s.status = 'decided'
  AND NOT EXISTS (SELECT FROM loanbook.change_sets newer
                  WHERE (newer.job_id, newer.proposed_by, newer.document_id)
                        = (s.job_id, s.proposed_by, s.document_id)
                    AND newer.revision > s.revision AND newer.status <> 'withdrawn')
  AND NOT EXISTS (SELECT FROM loanbook.proposed_changes c
                  WHERE c.change_set_id = s.change_set_id AND c.status = 'applied')
  AND EXISTS (
    SELECT FROM loanbook.proposed_changes c
    WHERE c.change_set_id = s.change_set_id AND NOT EXISTS (
      SELECT FROM loanbook.term_versions v
      JOIN loanbook.proposed_changes written ON written.change_id = v.change_id
      JOIN loanbook.change_sets ws ON ws.change_set_id = written.change_set_id
      WHERE v.loan_id = s.loan_id AND v.facility_id = c.facility_id AND v.term_key = c.term_key
        AND ws.document_order > s.document_order)
  )
"""

# Nothing told a job about decisions until now. One that waits for an approver would wait for good
# if nothing is left to approve, or if the agent first has to do a filing again. A queued job
# without an entry in the queue gets one from the first worker that looks.
JOBS_THAT_CAN_GO_ON = """
WITH back AS (
  UPDATE desk.jobs j SET state = 'queued', waiting_for = '{}', updated_at = now()
  WHERE state = 'waiting_for_person' AND waiting_for = ARRAY['approval']
    AND (NOT EXISTS (SELECT FROM loanbook.change_sets s
                     WHERE s.job_id = j.job_id AND s.proposed_by = j.started_by
                       AND s.status = 'pending')
         OR EXISTS (SELECT FROM loanbook.change_sets s
                    WHERE s.job_id = j.job_id AND s.proposed_by = j.started_by
                      AND s.redo_status = 'open'))
  RETURNING job_id
)
INSERT INTO desk.job_events (job_id, event_no, kind, details)
SELECT b.job_id, (SELECT coalesce(max(event_no), 0) + 1 FROM desk.job_events e
                  WHERE e.job_id = b.job_id),
       'queued', jsonb_build_object('reason', 'a person had decided before the upgrade')
FROM back b
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (
        TABLES,
        GRANTS,
        OPEN_PROPOSALS,
        REJECTED_FILINGS,
        JOBS_THAT_CAN_GO_ON,
    ):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
