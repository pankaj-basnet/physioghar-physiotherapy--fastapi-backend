"""The PhoneOtp migration is hand-written: keep it in step with schema.prisma."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = (ROOT / "prisma" / "schema.prisma").read_text(encoding="utf-8")
MIGRATION = (
    ROOT / "prisma" / "migrations" / "20261107110000_phone_otp" / "migration.sql"
).read_text(encoding="utf-8")

FIELDS = {
    "id", "phoneE164", "userId", "purpose", "codeHash", "salt", "expiresAt",
    "usedAt", "attempts", "createdAt",
}  # fmt: skip


def _model_body() -> str:
    match = re.search(r"model PhoneOtp \{(.*?)\n\}", SCHEMA, re.DOTALL)
    assert match
    return match.group(1)


def test_model_has_the_contract_fields_and_nothing_else():
    fields = {
        line.split()[0]
        for line in _model_body().splitlines()
        if line.strip() and not line.strip().startswith(("//", "@@"))
    }
    assert fields == FIELDS


def test_migration_columns_match_the_model():
    table = re.search(r'CREATE TABLE "PhoneOtp" \((.*?)\n\);', MIGRATION, re.DOTALL)
    assert table
    assert set(re.findall(r'^\s+"(\w+)" ', table.group(1), re.MULTILINE)) == FIELDS


def test_indexes_match():
    body = _model_body()
    assert "@@index([phoneE164, purpose])" in body
    assert "@@index([expiresAt])" in body
    assert 'CREATE INDEX "PhoneOtp_phoneE164_purpose_idx" ON "PhoneOtp"("phoneE164", "purpose");' in MIGRATION
    assert 'CREATE INDEX "PhoneOtp_expiresAt_idx" ON "PhoneOtp"("expiresAt");' in MIGRATION


def test_generated_client_has_the_model():
    from prisma.models import PhoneOtp

    assert set(PhoneOtp.model_fields) == FIELDS
