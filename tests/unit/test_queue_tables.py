"""The queue library and the tables that the migration makes for it belong together."""

from procrastinate.schema import SchemaManager

from loan_desk.db import MIGRATIONS_DIR


def test_the_migration_has_the_tables_of_the_installed_version() -> None:
    """If this fails after an upgrade, leave the copy alone. Put the library's own migrations,
    from its sql/migrations folder, into a new migration here, and compare with that."""
    (copy,) = MIGRATIONS_DIR.glob("procrastinate-*-schema.sql")
    assert copy.read_text().endswith(SchemaManager.get_schema())
