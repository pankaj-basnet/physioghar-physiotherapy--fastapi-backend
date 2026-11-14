"""The SmsMessage migration is hand-written: keep it in step with schema.prisma."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = (ROOT / "prisma" / "schema.prisma").read_text(encoding="utf-8")
MIGRATION = (
    ROOT / "prisma" / "migrations" / "20261107100000_sms_message" / "migration.sql"
).read_text(encoding="utf-8")

FIELDS = {
    "id", "userId", "phoneE164", "purpose", "provider", "status", "providerCode",
    "error", "segments", "costNpr", "ipHash", "idempotencyKey", "createdAt",
}  # fmt: skip


def _model_body() -> str:
    match = re.search(r"model SmsMessage \{(.*?)\n\}", SCHEMA, re.DOTALL)
    assert match
    return match.group(1)


def _schema_fields() -> set[str]:
    return {
        line.split()[0]
        for line in _model_body().splitlines()
        if line.strip() and not line.strip().startswith(("///", "//", "@@"))
    }


def _migration_columns() -> set[str]:
    table = re.search(r'CREATE TABLE "SmsMessage" \((.*?)\n\);', MIGRATION, re.DOTALL)
    assert table
    return set(re.findall(r'^\s+"(\w+)" ', table.group(1), re.MULTILINE))


def test_model_has_the_contract_fields_and_nothing_else():
    assert _schema_fields() == FIELDS


def test_migration_columns_match_the_model():
    assert _migration_columns() == FIELDS


def test_no_column_can_hold_the_code_or_the_text():
    assert not {"code", "text", "body", "message"} & _migration_columns()


def test_unique_key_and_indexes_match():
    body = _model_body()
    assert "idempotencyKey String   @unique" in body
    assert "@@index([createdAt])" in body
    assert "@@index([phoneE164, createdAt])" in body
    assert 'CREATE UNIQUE INDEX "SmsMessage_idempotencyKey_key"' in MIGRATION
    assert 'CREATE INDEX "SmsMessage_createdAt_idx"' in MIGRATION
    assert 'CREATE INDEX "SmsMessage_phoneE164_createdAt_idx"' in MIGRATION
    assert '"SmsMessage"("phoneE164", "createdAt")' in MIGRATION


def test_generated_client_has_the_model():
    from prisma.models import SmsMessage

    assert set(SmsMessage.model_fields) == FIELDS
