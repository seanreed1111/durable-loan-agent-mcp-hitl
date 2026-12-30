"""Two things that a proposed change now records about what it rests on.

Revision ID: 0003
Revises: 0002

``quotes_deleted_text`` marks a quote of words that the filing strikes out. Only a removed term can
have one, and the approver is told. Everything proposed before this quotes current text.

``facility_change_set_id`` is the proposal that names the line's facility, while the loan doesn't
have that facility yet. So the name that the approver sees is the one that gets written, and it is
frozen with the proposal it is in.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

COLUMNS = """
ALTER TABLE loanbook.proposed_changes
  ADD COLUMN quotes_deleted_text boolean NOT NULL DEFAULT false,
  ADD COLUMN facility_change_set_id uuid,      -- NULL when the loan has the facility
  ADD CONSTRAINT only_a_removed_term_quotes_deleted_text
    CHECK (NOT quotes_deleted_text OR new_value ->> 'kind' = 'removed'),
  ADD FOREIGN KEY (facility_change_set_id, facility_id) REFERENCES loanbook.proposed_facilities;
"""

# For what is already there: the newest proposal of the facility by the same person and job, up to
# the line's own filing. That is how it was looked up until now.
EARLIER_LINES = """
ALTER TABLE loanbook.proposed_changes DISABLE TRIGGER submitted_changes_stay_as_they_are;
UPDATE loanbook.proposed_changes c SET facility_change_set_id = (
  SELECT p.change_set_id FROM loanbook.proposed_facilities p
  JOIN loanbook.change_sets ps USING (change_set_id)
  WHERE p.facility_id = c.facility_id
    AND ps.proposed_by = s.proposed_by AND ps.job_id = s.job_id
    AND ps.loan_id = s.loan_id AND ps.document_order <= s.document_order
  ORDER BY ps.document_order DESC, ps.revision DESC LIMIT 1
)
FROM loanbook.change_sets s WHERE s.change_set_id = c.change_set_id;
ALTER TABLE loanbook.proposed_changes ENABLE TRIGGER submitted_changes_stay_as_they_are;
"""

FREEZE_FACILITIES = """
CREATE FUNCTION loanbook.keep_submitted_facilities() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF (SELECT status FROM loanbook.change_sets
      WHERE change_set_id = NEW.change_set_id) <> 'draft' THEN
    RAISE EXCEPTION 'a submitted facility can not be added or edited'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER submitted_facilities_stay_as_they_are
  BEFORE INSERT OR UPDATE ON loanbook.proposed_facilities
  FOR EACH ROW EXECUTE FUNCTION loanbook.keep_submitted_facilities();
"""


def upgrade() -> None:
    for script in (COLUMNS, EARLIER_LINES, FREEZE_FACILITIES):
        op.get_bind().exec_driver_sql(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
