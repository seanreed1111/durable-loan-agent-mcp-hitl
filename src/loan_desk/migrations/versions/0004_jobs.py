"""Jobs, what happened in them, what the model used, and the queue that hands them to a worker.

Revision ID: 0004
Revises: 0003

Everything is in the ``desk`` schema, next to the tables of the queue library. The loan of a job
isn't a foreign key: the roles that use these tables can't see the loan book, and the loan book
doesn't trust them.
"""

from pathlib import Path

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

QUEUE_TABLES = Path(__file__).parents[1] / "procrastinate-3.12.0-schema.sql"

TABLES = """
CREATE TABLE desk.jobs (
  job_id uuid PRIMARY KEY,
  loan_id text NOT NULL,
  started_by text NOT NULL,                    -- the subject that the loan book knows them by
  started_by_name text NOT NULL,
  idempotency_key text NOT NULL,
  state text NOT NULL CHECK (state IN
    ('queued','running','waiting_for_person','succeeded','failed','cancelled')),
  waiting_for text[] NOT NULL DEFAULT '{}'
    CHECK (waiting_for <@ ARRAY['approval','question','sign_in','spend_limit']),
  problem text,                                -- why it failed, or which limit it waits at
  attempts int NOT NULL DEFAULT 0,             -- runs that came to an end, good or bad
  lease_epoch int NOT NULL DEFAULT 0,          -- goes up with every claim, and with a cancel
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (started_by, idempotency_key),
  CHECK ((state = 'waiting_for_person') = (cardinality(waiting_for) > 0)),
  CHECK (state <> 'failed' OR problem IS NOT NULL)
);
CREATE UNIQUE INDEX one_active_job_per_loan ON desk.jobs (loan_id)
  WHERE state IN ('queued','running','waiting_for_person');

CREATE TABLE desk.job_events (                 -- numbered without gaps, for polling
  job_id uuid NOT NULL REFERENCES desk.jobs,
  event_no int NOT NULL CHECK (event_no > 0),
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  kind text NOT NULL,
  details jsonb NOT NULL,
  PRIMARY KEY (job_id, event_no)
);

CREATE TABLE desk.model_usage (                -- a row for each reply, and for what they don't show
  usage_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job_id uuid NOT NULL REFERENCES desk.jobs,
  message_id text,                             -- NULL for the rest of the SDK's own total
  document_id text NOT NULL,
  attempt int NOT NULL,
  model_source text NOT NULL,                  -- only 'claude' costs anything
  model text NOT NULL,                         -- the one that answered
  started_at timestamptz NOT NULL,
  seconds double precision NOT NULL,
  input_tokens int NOT NULL,
  output_tokens int NOT NULL,
  cache_write_tokens int NOT NULL,
  cache_read_tokens int NOT NULL,
  usd numeric(12,6) NOT NULL,                  -- at API prices, also when it was free
  UNIQUE (job_id, message_id)
);
CREATE INDEX model_usage_by_time ON desk.model_usage (model_source, started_at);
"""

# Nobody can delete a job, or change who started it or for which loan. What happened and what was
# used can only be added to. The API starts jobs and the worker runs them. Only it reads the queue.
GRANTS = """
GRANT SELECT ON desk.jobs, desk.job_events, desk.model_usage TO desk_api, desk_worker;
GRANT INSERT ON desk.jobs TO desk_api;
GRANT UPDATE (state, waiting_for, problem, attempts, lease_epoch, updated_at)
  ON desk.jobs TO desk_api, desk_worker;
GRANT INSERT ON desk.job_events TO desk_api, desk_worker;
GRANT INSERT ON desk.model_usage TO desk_worker;

GRANT SELECT, INSERT ON desk.procrastinate_jobs, desk.procrastinate_events
  TO desk_api, desk_worker;
GRANT USAGE ON SEQUENCE desk.procrastinate_jobs_id_seq, desk.procrastinate_events_id_seq
  TO desk_api, desk_worker;
GRANT UPDATE ON desk.procrastinate_jobs TO desk_worker;
GRANT SELECT, INSERT, UPDATE, DELETE ON desk.procrastinate_workers TO desk_worker;
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    run("SET LOCAL search_path = desk")
    run(QUEUE_TABLES.read_text(encoding="utf-8").replace("%", "%%"))  # psycopg reads % as its own
    run("SET LOCAL search_path TO DEFAULT")
    run(TABLES)
    run(GRANTS)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
