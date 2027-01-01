"""Who has signed in: browser sessions, and the encrypted sign-ins of the pages and of the agent.

Revision ID: 0006
Revises: 0005

The two tables of tokens are encrypted with two different keys, which aren't in the database. The
worker has a right to one of them only. A session is found by a fingerprint of the browser's
cookie, so whoever reads the table can't make a cookie from it.
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE desk.agent_oauth_values (         -- of desk-agent: what the agent works with
  store_key text PRIMARY KEY,
  value bytea NOT NULL,                        -- AES-256-GCM, bound to the table and the key
  expires_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE desk.web_oauth_values (           -- of desk-web: what a person decides with
  store_key text PRIMARY KEY,
  value bytea NOT NULL,
  expires_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE desk.web_sessions (
  session_key text PRIMARY KEY,                -- a keyed fingerprint of the cookie
  subject text NOT NULL,                       -- as the loan book knows them
  name text NOT NULL,
  is_analyst boolean,                          -- NULL until Keycloak was asked for the agent
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL              -- when Keycloak's sign-in ends
);

CREATE TABLE desk.agent_sign_ins (             -- when a person last let the agent work for them
  subject text PRIMARY KEY,
  name text NOT NULL,
  signed_in_at timestamptz NOT NULL,
  signed_out_at timestamptz                    -- NULL once they are back
);
"""

GRANTS = """
GRANT SELECT, INSERT, UPDATE, DELETE
  ON desk.agent_oauth_values, desk.web_oauth_values, desk.web_sessions TO desk_api;
GRANT SELECT, INSERT, UPDATE ON desk.agent_sign_ins TO desk_api;
GRANT SELECT, UPDATE (value, expires_at, updated_at) ON desk.agent_oauth_values TO desk_worker;
GRANT SELECT ON desk.agent_sign_ins TO desk_worker;
"""

# Until now the job API took every request to be from a name in its settings, while the agent
# already worked with a real sign-in. The loan book has seen that one, for every run of a job. With
# it, a job from before belongs to the person who can sign in.
REAL_STARTERS = """
UPDATE desk.jobs j SET started_by = e.subject
FROM (
  SELECT job_id, min(started_by) AS subject FROM loanbook.job_epochs
  WHERE started_by NOT LIKE 'typed:%%'
  GROUP BY job_id HAVING count(*) = 1
) e
WHERE e.job_id = j.job_id AND j.started_by LIKE 'typed:%%'
"""

# Nobody can sign in as a typed name. An unfinished job of one would keep its loan busy for good.
CANCEL_THE_REST = """
WITH stopped AS (
  UPDATE desk.jobs
  SET state = 'cancelled', waiting_for = '{}', problem = NULL, lease_epoch = lease_epoch + 1,
      updated_at = now()
  WHERE started_by LIKE 'typed:%%' AND state IN ('queued','running','waiting_for_person')
  RETURNING job_id
)
INSERT INTO desk.job_events (job_id, event_no, kind, details)
SELECT s.job_id, (SELECT coalesce(max(event_no), 0) + 1 FROM desk.job_events e
                  WHERE e.job_id = s.job_id),
       'cancelled',
       jsonb_build_object('reason', 'it was started under a typed name, from before sign-in')
FROM stopped s
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (TABLES, GRANTS, REAL_STARTERS, CANCEL_THE_REST):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
