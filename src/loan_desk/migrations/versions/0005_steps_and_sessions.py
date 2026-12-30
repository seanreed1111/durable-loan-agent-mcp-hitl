"""What a job needs so that another worker can carry on with it: steps, transcripts and run numbers.

Revision ID: 0005
Revises: 0004

The run numbers are in the ``loanbook`` schema, because the loan book checks them by itself. It
can't see the jobs, and it doesn't trust the programs that can.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

TABLES = """
ALTER TABLE desk.jobs
  ADD COLUMN session_id uuid,                  -- the agent's conversation that a run may resume
  ADD COLUMN claim_id uuid;                    -- made up by the worker, so it knows its own claim

CREATE TABLE desk.job_steps (                  -- one for each filing that wasn't settled before
  job_id uuid NOT NULL REFERENCES desk.jobs,
  document_id text NOT NULL,
  document_order int NOT NULL,
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','done')),
  attempts int NOT NULL DEFAULT 0,             -- tries begun, those of killed workers too
  problem text,                                -- how the last try ended, if it didn't finish
  change_set_id uuid,                          -- what the loan book had when the step was done
  changes int,
  started_at timestamptz,
  finished_at timestamptz,
  PRIMARY KEY (job_id, document_id)
);

CREATE TABLE desk.session_entries (            -- the agent's transcripts, one row for each line
  entry_no bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job_id uuid NOT NULL REFERENCES desk.jobs,
  project_key text NOT NULL,                   -- the SDK's name for the folder that it runs in
  session_id text NOT NULL,
  subpath text NOT NULL DEFAULT '',
  uuid text,                                   -- NULL for lines that have none
  kind text NOT NULL,                          -- the entry's type
  entry json NOT NULL,                         -- never read with ->>, which fails if a NUL is in it
  UNIQUE (job_id, project_key, session_id, subpath, uuid)
);

CREATE TABLE loanbook.job_epochs (             -- the newest run of a job that it was told of
  job_id uuid NOT NULL,
  started_by text NOT NULL,                    -- so that nobody can lock another person's job
  epoch int NOT NULL CHECK (epoch > 0),
  PRIMARY KEY (job_id, started_by)
);
"""

# Jobs from before this version keep what they have done.
EARLIER_JOBS = """
INSERT INTO desk.job_steps
  (job_id, document_id, document_order, state, attempts, change_set_id, changes,
   started_at, finished_at)
SELECT job_id, details ->> 'document_id', min(event_no), 'done', 1,
       (array_agg((details ->> 'change_set_id')::uuid ORDER BY event_no DESC))[1],
       (array_agg((details ->> 'changes')::int ORDER BY event_no DESC))[1],
       min(at), max(at)
FROM desk.job_events WHERE kind = 'filing_submitted'
GROUP BY job_id, details ->> 'document_id';
"""

# The API shows the steps, and gives them new tries when a person resumes a job. Only the worker
# can read a transcript.
GRANTS = """
GRANT UPDATE (session_id, claim_id) ON desk.jobs TO desk_worker;
GRANT SELECT ON desk.job_steps TO desk_api, desk_worker;
GRANT UPDATE (attempts, problem) ON desk.job_steps TO desk_api;
GRANT INSERT, UPDATE, DELETE ON desk.job_steps TO desk_worker;
GRANT SELECT, INSERT ON desk.session_entries TO desk_worker;
GRANT SELECT, INSERT, UPDATE (epoch) ON loanbook.job_epochs TO loanbook_app;
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (TABLES, EARLIER_JOBS, GRANTS):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
