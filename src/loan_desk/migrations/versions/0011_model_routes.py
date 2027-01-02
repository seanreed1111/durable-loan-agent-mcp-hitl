"""Which model did each step of a job and why, and what a first look at a long filing has found.

Revision ID: 0011
Revises: 0010
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE desk.model_routes (               -- one for each time that a model was given a step
  route_id uuid PRIMARY KEY,
  job_id uuid NOT NULL REFERENCES desk.jobs,
  document_id text NOT NULL,
  attempt int NOT NULL,                        -- the run of the job
  step text NOT NULL CHECK (step IN ('first_look','filing','redo')),
  model text NOT NULL,                         -- who was asked. model_usage has who answered
  effort text NOT NULL,
  reason text NOT NULL,
  passed_on jsonb,                             -- what the main model was told after a first look
  taken_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX model_routes_by_job ON desk.model_routes (job_id, document_id);

CREATE TABLE desk.screenings (                 -- one for each session of a first look
  route_id uuid PRIMARY KEY REFERENCES desk.model_routes,
  fingerprint text NOT NULL,                   -- of the filing and the tracked terms, as they were
  section_ids text[] NOT NULL,                 -- those that it was given
  outcome text NOT NULL DEFAULT 'begun' CHECK (outcome IN ('begun','reported','failed','stopped')),
  passages jsonb NOT NULL DEFAULT '[]',
  unread text[] NOT NULL DEFAULT '{}',         -- those that it never opened in full
  problem text,
  ended_at timestamptz
);

-- NULL for what was used before this version.
ALTER TABLE desk.model_usage ADD COLUMN route_id uuid REFERENCES desk.model_routes;
"""

# The API shows them. Nobody can change a route, and a first look only once, when it ends.
GRANTS = """
GRANT SELECT ON desk.model_routes, desk.screenings TO desk_api, desk_worker;
GRANT INSERT ON desk.model_routes, desk.screenings TO desk_worker;
GRANT UPDATE (outcome, passages, unread, problem, ended_at) ON desk.screenings TO desk_worker;
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (TABLES, GRANTS):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
