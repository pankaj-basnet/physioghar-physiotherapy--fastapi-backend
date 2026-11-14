"""docs/phone_numbers.md carries the SQL a `prisma db push` database needs once.
It must stay the migration's own statements."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = (ROOT / "prisma" / "migrations" / "20261107090000_phone_identity" / "migration.sql").read_text(
    encoding="utf-8"
)
DOC = (ROOT / "docs" / "phone_numbers.md").read_text(encoding="utf-8")


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _statement(start: str) -> str:
    begin = MIGRATION.index(start)
    return MIGRATION[begin : MIGRATION.index(";", begin) + 1]


def _db_push_section() -> str:
    assert "## Deploys that use `prisma db push`" in DOC
    return DOC.split("## Deploys that use `prisma db push`", 1)[1]


def test_the_backfill_statement_is_the_migrations():
    assert _flat(_statement('UPDATE "User" AS u')) in _flat(_db_push_section())


def test_the_index_statement_is_the_migrations_and_idempotent():
    index = _statement("CREATE UNIQUE INDEX").replace("CREATE UNIQUE INDEX", "CREATE UNIQUE INDEX IF NOT EXISTS")

    assert _flat(index) in _flat(_db_push_section())


def test_the_section_lists_duplicates_and_unconverted_rows():
    section = _db_push_section()

    assert 'HAVING count(*) > 1' in section
    assert '"phoneE164" IS NULL' in section
    assert "can drop it again" in section
