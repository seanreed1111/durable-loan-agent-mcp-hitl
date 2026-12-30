"""A removed term can be shown with the words that the filing strikes out.

Revision ID: 0003
Revises: 0002

``quotes_deleted_text`` marks such a quote, so that the approver is told what it is. The database
refuses one for any other kind of change. Everything proposed before this quotes current text.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().exec_driver_sql(
        """
        ALTER TABLE loanbook.proposed_changes
          ADD COLUMN quotes_deleted_text boolean NOT NULL DEFAULT false,
          ADD CONSTRAINT only_a_removed_term_quotes_deleted_text
            CHECK (NOT quotes_deleted_text OR new_value ->> 'kind' = 'removed');
        """
    )


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
