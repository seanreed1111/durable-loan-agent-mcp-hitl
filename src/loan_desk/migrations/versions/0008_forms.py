"""The agent's questions and people's answers, which later jobs for the loan go by as well.

Revision ID: 0008
Revises: 0007

A question and its answer are one row. What people have answered about a loan is kept nowhere else,
so there is no copy of it that could differ. That a filing waits for an answer isn't written down
either: it follows from its open question.
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE desk.forms (
  form_id uuid PRIMARY KEY,
  job_id uuid NOT NULL REFERENCES desk.jobs,
  loan_id text NOT NULL,                       -- the job's
  document_id text NOT NULL,                   -- the filing that waits for the answer
  kind text NOT NULL
    CHECK (kind IN ('missing_document','conflicting_sources','unclear_facility')),
  details jsonb NOT NULL,                      -- its passages, facilities, and the agent's words
  question_sha256 text NOT NULL,               -- the same for the same question, in every job
  asked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','answered','closed')),
  answer jsonb,
  answered_by text,                            -- the person's Keycloak id
  answered_by_name text,
  answered_at timestamptz,
  closed_because text,                         -- why nobody has to answer it any more
  CHECK ((state = 'answered') = (answer IS NOT NULL)),
  CHECK (num_nulls(answer, answered_by, answered_by_name, answered_at) IN (0, 4)),
  CHECK ((state = 'closed') = (closed_because IS NOT NULL))
);
CREATE UNIQUE INDEX one_open_question_per_filing ON desk.forms (job_id, document_id)
  WHERE state = 'open';
CREATE INDEX forms_by_loan ON desk.forms (loan_id, asked_at);

CREATE FUNCTION desk.refuse_to_change_a_form() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION USING MESSAGE = 'this question is ' || OLD.state || ' and stays as it is';
END $$;
CREATE TRIGGER an_answer_stays BEFORE UPDATE ON desk.forms
  FOR EACH ROW WHEN (OLD.state <> 'open') EXECUTE FUNCTION desk.refuse_to_change_a_form();
"""

# Only the worker can ask, and only the job API can answer. So the agent's program can't answer its
# own question. Nobody can delete one.
GRANTS = """
GRANT SELECT ON desk.forms TO desk_api, desk_worker;
GRANT INSERT (form_id, job_id, loan_id, document_id, kind, details, question_sha256)
  ON desk.forms TO desk_worker;
GRANT UPDATE (state, closed_because) ON desk.forms TO desk_api, desk_worker;
GRANT UPDATE (answer, answered_by, answered_by_name, answered_at) ON desk.forms TO desk_api;
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (TABLES, GRANTS):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
