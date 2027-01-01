"""Each row of the audit log has the hash of the one before, so that a later change shows.

Revision ID: 0010
Revises: 0009

The hash covers every other column: the row as JSON with sorted keys and no spaces, and the time as
Postgres writes it in JSON, in UTC. ``audit/verify.py`` works it out again, in Python. If a later
migration adds a column, the rows that are there already have to keep their hashes.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

COLUMNS = """
ALTER TABLE audit.events ADD COLUMN prev_sha256 text, ADD COLUMN row_sha256 text;
"""

HASHING = """
CREATE FUNCTION audit.canonical_json(data jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
BEGIN
  CASE jsonb_typeof(data)
    WHEN 'object' THEN
      RETURN '{' || coalesce(
        (SELECT string_agg(to_json(key)::text || ':' || audit.canonical_json(value), ','
                           ORDER BY key COLLATE "C")
         FROM jsonb_each(data)), '') || '}';
    WHEN 'array' THEN
      RETURN '[' || coalesce(
        (SELECT string_agg(audit.canonical_json(value), ',' ORDER BY place)
         FROM jsonb_array_elements(data) WITH ORDINALITY AS item(value, place)), '') || ']';
    ELSE
      RETURN data::text;
  END CASE;
END;
$$;

CREATE FUNCTION audit.hash_of(event audit.events) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog SET timezone = 'UTC' AS $$
  SELECT encode(
    sha256(convert_to(audit.canonical_json(to_jsonb(event) - 'row_sha256'), 'UTF8')), 'hex');
$$;
REVOKE EXECUTE ON FUNCTION audit.canonical_json, audit.hash_of FROM PUBLIC;

-- Always empty. Locking it lets one row in at a time, and no server or worker has a right to it. An
-- advisory lock could be held by any of them.
CREATE TABLE audit.turn ();
"""

# The lock lasts until the caller's transaction ends, so the next caller sees this row. Without it,
# two rows could follow on the same one. The unique constraint below refuses that in any case.
# A taken-over filings server could otherwise write rows that look like the loan book's.
APPEND = """
CREATE OR REPLACE FUNCTION audit.append(
  actor_sub text, actor_name text, client_id text,
  server text, tool text, outcome text,
  job_id uuid, tool_use_id text,
  subject_ids jsonb, arguments_sha256 text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  own_name CONSTANT text := CASE session_user
    WHEN 'filings_app' THEN 'filings' WHEN 'loanbook_app' THEN 'loanbook' END;
  event audit.events;
BEGIN
  IF $4 <> own_name THEN
    RAISE EXCEPTION USING
      MESSAGE = session_user || ' can only log its own calls, not those of ' || $4,
      ERRCODE = 'insufficient_privilege';
  END IF;
  LOCK TABLE audit.turn IN EXCLUSIVE MODE;
  event.event_id := nextval(pg_get_serial_sequence('audit.events', 'event_id'));
  event.at := clock_timestamp();
  event.actor_sub := $1;
  event.actor_name := $2;
  event.client_id := $3;
  event.server := $4;
  event.tool := $5;
  event.outcome := $6;
  event.job_id := $7;
  event.tool_use_id := $8;
  event.subject_ids := $9;
  event.arguments_sha256 := $10;
  event.prev_sha256 := coalesce(
    (SELECT last.row_sha256 FROM audit.events last ORDER BY last.event_id DESC LIMIT 1),
    repeat('0', 64));
  event.row_sha256 := audit.hash_of(event);
  INSERT INTO audit.events OVERRIDING SYSTEM VALUE SELECT event.*;
  RETURN event.event_id;
END;
$$;
"""

# Rows from before get their hashes now. That can't show what happened to them earlier, so the log
# says itself where the chain begins.
OLD_ROWS = """
ALTER TABLE audit.events DISABLE TRIGGER events_are_append_only;
DO $$
DECLARE
  old audit.events;
  last_sha256 text := repeat('0', 64);
  rows_before int := 0;
BEGIN
  FOR old IN SELECT * FROM audit.events ORDER BY event_id LOOP
    old.prev_sha256 := last_sha256;
    last_sha256 := audit.hash_of(old);
    UPDATE audit.events SET prev_sha256 = old.prev_sha256, row_sha256 = last_sha256
    WHERE event_id = old.event_id;
    rows_before := rows_before + 1;
  END LOOP;
  IF rows_before > 0 THEN
    PERFORM audit.append(NULL, NULL, 'desk-cli', 'audit', 'begin_chain', 'ok', NULL, NULL,
                         jsonb_build_object('rows_before', rows_before),
                         encode(sha256('{}'), 'hex'));
  END IF;
END;
$$;
ALTER TABLE audit.events
  ALTER COLUMN prev_sha256 SET NOT NULL,
  ALTER COLUMN row_sha256 SET NOT NULL,
  ADD CONSTRAINT one_row_follows_another UNIQUE (prev_sha256);
ALTER TABLE audit.events ENABLE ALWAYS TRIGGER events_are_append_only;
"""

# For `desk audit show`, which looks for a job's rows, or those about a proposal.
INDEXES = """
CREATE INDEX events_of_a_job ON audit.events (job_id, event_id);
CREATE INDEX events_about ON audit.events USING gin (subject_ids jsonb_path_ops);
"""


def upgrade() -> None:
    run = op.get_bind().exec_driver_sql
    for script in (COLUMNS, HASHING, APPEND, OLD_ROWS, INDEXES):
        run(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
