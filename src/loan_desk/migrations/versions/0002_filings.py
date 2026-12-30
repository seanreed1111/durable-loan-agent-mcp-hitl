"""The filings: documents, their sections, and the marked text of every block.

Revision ID: 0002
Revises: 0001

Only the owner writes here, through `desk loan seed`. The two roles that read filings can't
change one, so nothing the agent does can touch the text that its quotes are checked against.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = """
CREATE TABLE filings.documents (
  loan_id text NOT NULL REFERENCES loanbook.loans,
  document_id text NOT NULL,
  document_order int NOT NULL,                 -- filing order within the loan
  title text NOT NULL,
  dated date NOT NULL,
  file_sha256 text NOT NULL,                   -- of the HTML file, so a changed file is noticed
  parsed_sha256 text NOT NULL,                 -- of what the parser made of it
  loaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (loan_id, document_id),
  UNIQUE (loan_id, document_order)
);

CREATE TABLE filings.sections (
  loan_id text NOT NULL,
  document_id text NOT NULL,
  section_id text NOT NULL,                    -- from the heading's number, like 7.12
  section_order int NOT NULL,
  heading text NOT NULL,
  current_length int NOT NULL,                 -- characters of current text
  PRIMARY KEY (loan_id, document_id, section_id),
  UNIQUE (loan_id, document_id, section_order),
  FOREIGN KEY (loan_id, document_id) REFERENCES filings.documents ON DELETE CASCADE
);

CREATE TABLE filings.blocks (                  -- a paragraph, list item, heading or table row
  loan_id text NOT NULL,
  document_id text NOT NULL,
  block_no int NOT NULL,
  section_id text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('paragraph','list_item','heading','table_row')),
  runs jsonb NOT NULL,                         -- [{"mark": "deleted", "text": "LIBOR"}, ...]
  current_text text NOT NULL,                  -- without the deleted runs, so it can be empty
  full_text text NOT NULL,                     -- every run
  current_search tsvector NOT NULL
    GENERATED ALWAYS AS (to_tsvector('english', current_text)) STORED,
  PRIMARY KEY (loan_id, document_id, block_no),
  FOREIGN KEY (loan_id, document_id, section_id) REFERENCES filings.sections ON DELETE CASCADE
);
CREATE INDEX ON filings.blocks (loan_id, document_id, section_id, block_no);
CREATE INDEX ON filings.blocks USING gin (current_search);
"""

GRANTS = """
GRANT SELECT ON filings.documents, filings.sections, filings.blocks TO filings_app, loanbook_app;
"""


def upgrade() -> None:
    for script in (TABLES, GRANTS):
        op.get_bind().exec_driver_sql(script)


def downgrade() -> None:
    raise NotImplementedError("Migrations only go forward.")
