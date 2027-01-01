"""The agent's notes for a job, which outlast its conversation.

Revision ID: 0009
Revises: 0008
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE desk.job_notes (
  job_id uuid NOT NULL REFERENCES desk.jobs,
  note_key text NOT NULL CHECK (note_key ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
  document_id text NOT NULL,                   -- the filing that the agent was working on
  note text NOT NULL CHECK (char_length(note) BETWEEN 1 AND 300),
  saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (job_id, note_key)
);
"""

# Nobody but the worker has to do with them. It can replace a note but not delete one.
GRANTS = """
GRANT SELECT, INSERT ON desk.job_notes TO desk_worker;
GRANT UPDATE (document_id, note, saved_at) ON desk.job_notes TO desk_worker;
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (TABLES, GRANTS):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
