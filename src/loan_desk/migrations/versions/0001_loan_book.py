"""The loan book, the audit log, and the roles that keep them apart.

Revision ID: 0001
Revises:

Four schemas. ``loanbook`` holds proposals and the loan terms themselves, ``audit`` holds the
log, and ``filings`` and ``desk`` are empty until later phases fill them.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

ROLES = ("filings_app", "loanbook_app", "desk_api", "desk_worker")

TABLES = """
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE SCHEMA filings;
CREATE SCHEMA loanbook;
CREATE SCHEMA audit;
CREATE SCHEMA desk;

CREATE TABLE loanbook.loans (
  loan_id text PRIMARY KEY,
  borrower text NOT NULL,
  title text NOT NULL
);

CREATE TABLE loanbook.facilities (
  loan_id text NOT NULL REFERENCES loanbook.loans,
  facility_id text NOT NULL,                   -- 'all' for terms that cover the whole loan
  name text NOT NULL,
  PRIMARY KEY (loan_id, facility_id)
);

CREATE TABLE loanbook.term_definitions (
  term_key text PRIMARY KEY,
  label text NOT NULL,
  value_kind text NOT NULL,                    -- names a model in loanbook/values.py
  is_per_facility boolean NOT NULL
);

CREATE TABLE loanbook.change_sets (            -- what one job proposes for one filing
  change_set_id uuid PRIMARY KEY,
  loan_id text NOT NULL REFERENCES loanbook.loans,
  document_id text NOT NULL,
  document_order int NOT NULL,                 -- filing order within the loan
  job_id uuid NOT NULL,
  revision int NOT NULL DEFAULT 1,             -- goes up with every new set
  rework_no int NOT NULL DEFAULT 0             -- goes up only after a rejection
    CHECK (rework_no BETWEEN 0 AND 2),
  proposed_by text NOT NULL,
  proposed_by_name text NOT NULL,
  status text NOT NULL CHECK (status IN
    ('draft','pending','decided','no_changes','expired','withdrawn')),
  redo_status text NOT NULL DEFAULT 'none' CHECK (redo_status IN ('none','open','closed')),
  payload_sha256 text,                         -- set when it becomes pending
  expires_at timestamptz,
  decided_by text,
  decided_by_name text,
  decided_at timestamptz,
  decision_sha256 text,                        -- makes a repeated decision safe
  UNIQUE (proposed_by, job_id, document_id, revision)
);

CREATE TABLE loanbook.proposed_facilities (    -- written when a line using it is approved
  change_set_id uuid NOT NULL REFERENCES loanbook.change_sets,
  facility_id text NOT NULL,
  name text NOT NULL,
  source_quote text NOT NULL,
  PRIMARY KEY (change_set_id, facility_id)
);

CREATE TABLE loanbook.proposed_changes (
  change_id uuid PRIMARY KEY,
  change_set_id uuid NOT NULL REFERENCES loanbook.change_sets,
  facility_id text NOT NULL,
  term_key text NOT NULL REFERENCES loanbook.term_definitions,
  new_value jsonb NOT NULL,                    -- {"kind":"removed"} when a term is deleted
  is_conditional boolean NOT NULL,             -- effective only once conditions are met
  effective_from date,                         -- the agent's date, NULL while conditional
  decided_effective_from date,                 -- the approver's date for a conditional line
  base_term_version_id bigint,                 -- the written version it builds on, or
  base_change_id uuid REFERENCES loanbook.proposed_changes,  -- the pending line it builds on
  source_section text NOT NULL,
  source_quote text NOT NULL,                  -- the service checks it is in that section
  agent_reason text NOT NULL,
  status text NOT NULL CHECK (status IN
    ('pending','applied','rejected','stale','expired','withdrawn')),
  reject_reason text,
  CHECK (is_conditional = (effective_from IS NULL)),
  CHECK (num_nonnulls(base_term_version_id, base_change_id) <= 1),  -- none: first value
  UNIQUE (change_set_id, facility_id, term_key)
);

CREATE TABLE loanbook.term_versions (          -- the system of record
  term_version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  loan_id text NOT NULL,
  facility_id text NOT NULL,
  term_key text NOT NULL REFERENCES loanbook.term_definitions,
  value jsonb NOT NULL,
  valid daterange NOT NULL CHECK (NOT isempty(valid)),
  change_id uuid NOT NULL UNIQUE               -- a change is written at most once
    REFERENCES loanbook.proposed_changes,
  approved_by text NOT NULL,
  approved_by_name text NOT NULL,
  approved_at timestamptz NOT NULL,
  FOREIGN KEY (loan_id, facility_id) REFERENCES loanbook.facilities,
  UNIQUE (loan_id, facility_id, term_key, valid WITHOUT OVERLAPS)
);

ALTER TABLE loanbook.proposed_changes
  ADD FOREIGN KEY (base_term_version_id) REFERENCES loanbook.term_versions;

CREATE TABLE audit.events (                    -- append-only: the triggers below see to it
  event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT clock_timestamp(),
  actor_sub text,
  actor_name text,
  client_id text,
  server text NOT NULL,
  tool text NOT NULL,
  outcome text NOT NULL CHECK (outcome IN ('ok','refused','denied','error')),
  job_id uuid,
  tool_use_id text,
  subject_ids jsonb NOT NULL,                  -- change set, change and version ids
  arguments_sha256 text NOT NULL
);
"""

# The triggers fire per statement, so TRUNCATE and an UPDATE that matches no row are refused too.
# ENABLE ALWAYS keeps them on even when a session sets session_replication_role to replica.
AUDIT_RULES = """
CREATE FUNCTION audit.refuse_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = 'audit.events is append-only: ' || TG_OP || ' refused',
    ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER events_are_append_only
  BEFORE UPDATE OR DELETE OR TRUNCATE ON audit.events
  FOR EACH STATEMENT EXECUTE FUNCTION audit.refuse_change();
ALTER TABLE audit.events ENABLE ALWAYS TRIGGER events_are_append_only;

CREATE FUNCTION audit.append(
  actor_sub text, actor_name text, client_id text,
  server text, tool text, outcome text,
  job_id uuid, tool_use_id text,
  subject_ids jsonb, arguments_sha256 text
) RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
  INSERT INTO audit.events (actor_sub, actor_name, client_id, server, tool, outcome,
                            job_id, tool_use_id, subject_ids, arguments_sha256)
  VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
  RETURNING event_id;
$$;
REVOKE EXECUTE ON FUNCTION audit.append FROM PUBLIC;
"""

# What the grants can't say. A proposal is frozen once it is submitted, and for good once it is
# written, because its quote is the evidence for the term. A written version can only be closed.
LOAN_BOOK_RULES = """
CREATE FUNCTION loanbook.keep_submitted_changes() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
  outcome CONSTANT text[] := ARRAY['status', 'reject_reason', 'decided_effective_from'];
BEGIN
  IF OLD.status = 'applied' OR (
    to_jsonb(NEW) - outcome IS DISTINCT FROM to_jsonb(OLD) - outcome
    AND (SELECT status FROM loanbook.change_sets
         WHERE change_set_id = OLD.change_set_id) <> 'draft'
  ) THEN
    RAISE EXCEPTION 'a submitted change can not be edited'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER submitted_changes_stay_as_they_are
  BEFORE UPDATE ON loanbook.proposed_changes
  FOR EACH ROW EXECUTE FUNCTION loanbook.keep_submitted_changes();

CREATE FUNCTION loanbook.only_close_versions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF to_jsonb(NEW) - 'valid' IS DISTINCT FROM to_jsonb(OLD) - 'valid'
     OR NOT upper_inf(OLD.valid) OR upper_inf(NEW.valid)
     OR lower(NEW.valid) IS DISTINCT FROM lower(OLD.valid) THEN
    RAISE EXCEPTION 'a written loan term can only be given an end date, once'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER versions_can_only_be_closed
  BEFORE UPDATE ON loanbook.term_versions
  FOR EACH ROW EXECUTE FUNCTION loanbook.only_close_versions();
"""

# Nobody gets DELETE. The trigger above limits what an update of a version can do. desk_api and
# desk_worker get no rights at all on loanbook, so neither can write a loan term.
GRANTS = """
GRANT USAGE ON SCHEMA audit TO filings_app, loanbook_app;
GRANT EXECUTE ON FUNCTION audit.append TO filings_app, loanbook_app;
GRANT SELECT ON audit.events TO loanbook_app;

GRANT USAGE ON SCHEMA filings TO filings_app, loanbook_app;
GRANT USAGE ON SCHEMA desk TO desk_api, desk_worker;

GRANT USAGE ON SCHEMA loanbook TO loanbook_app;
GRANT SELECT ON ALL TABLES IN SCHEMA loanbook TO loanbook_app;
GRANT INSERT ON loanbook.facilities, loanbook.change_sets, loanbook.proposed_facilities,
  loanbook.proposed_changes, loanbook.term_versions TO loanbook_app;
GRANT UPDATE ON loanbook.change_sets, loanbook.proposed_facilities, loanbook.proposed_changes
  TO loanbook_app;
GRANT UPDATE (valid) ON loanbook.term_versions TO loanbook_app;
"""


def _create_roles() -> str:
    """Roles belong to the whole Postgres server, so another database there may have made them.

    They get no password here, and can't sign in until something gives them one.
    """
    return "\n".join(
        f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN
            CREATE ROLE {role} LOGIN;
          END IF;
        END $$;
        """
        for role in ROLES
    )


def upgrade() -> None:
    for script in (_create_roles(), TABLES, AUDIT_RULES, LOAN_BOOK_RULES, GRANTS):
        op.get_bind().exec_driver_sql(script)


def downgrade() -> None:
    raise NotImplementedError("Going back would delete the loan terms and the audit log.")
