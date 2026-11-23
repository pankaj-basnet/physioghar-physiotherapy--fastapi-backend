"""SCRUM-149: the migration and schema.prisma describe the same columns, and the
backfill makes directory-only therapists clinic-based."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SQL = (ROOT / "prisma/migrations/20261123120000_where_i_work/migration.sql").read_text(encoding="utf-8")
SCHEMA = (ROOT / "prisma/schema.prisma").read_text(encoding="utf-8")


def _enum_values(text, name):
    body = re.search(rf"enum {name} \{{(.*?)\}}", text, re.S).group(1)
    return body.split()


def test_work_mode_enum_matches():
    sql = re.search(r"CREATE TYPE \"WorkMode\" AS ENUM \((.*?)\)", SQL).group(1)
    assert re.findall(r"'(\w+)'", sql) == _enum_values(SCHEMA, "WorkMode")


def test_review_status_enum_matches():
    sql = re.search(r"CREATE TYPE \"ClinicReviewStatus\" AS ENUM \((.*?)\)", SQL).group(1)
    assert re.findall(r"'(\w+)'", sql) == _enum_values(SCHEMA, "ClinicReviewStatus")


def test_new_therapist_column_defaults_to_home_visits():
    assert 'ADD COLUMN "workMode" "WorkMode" NOT NULL DEFAULT \'HOME_VISIT\'' in SQL
    assert re.search(r"workMode\s+WorkMode\s+@default\(HOME_VISIT\)", SCHEMA)


def test_directory_only_therapists_are_backfilled_to_clinic():
    assert (
        'UPDATE "Therapist" SET "workMode" = \'CLINIC\' WHERE "listingType" = \'INFO_ONLY\''
        in SQL
    )


def test_new_clinic_columns_are_in_both():
    clinic = re.search(r"model Clinic \{(.*?)\n\}", SCHEMA, re.S).group(1)
    for column, schema_default in {
        "ownerTherapistId": None,
        "facilities": "@default([])",
        "isActive": "@default(true)",
        "reviewStatus": "@default(APPROVED)",
        "reviewNote": None,
    }.items():
        assert f'"{column}"' in SQL, column
        assert re.search(rf"^\s+{column}\s", clinic, re.M), column
        if schema_default:
            assert schema_default in clinic, column
    assert "\"reviewStatus\" \"ClinicReviewStatus\" NOT NULL DEFAULT 'APPROVED'" in SQL
    assert 'ADD COLUMN "isActive" BOOLEAN NOT NULL DEFAULT true' in SQL


def test_photo_table_and_indexes_match():
    assert 'CREATE TABLE "ClinicPhoto"' in SQL
    photo = re.search(r"model ClinicPhoto \{(.*?)\n\}", SCHEMA, re.S).group(1)
    for column in ("id", "clinicId", "caption", "url", "sortOrder", "createdAt"):
        assert f'"{column}"' in SQL
        assert re.search(rf"^\s+{column}\s", photo, re.M)
    assert "@@index([clinicId])" in photo
    assert 'CREATE INDEX "ClinicPhoto_clinicId_idx"' in SQL
    assert 'FOREIGN KEY ("clinicId") REFERENCES "Clinic"("id") ON DELETE CASCADE' in SQL
    assert "onDelete: Cascade" in photo


def test_owner_link_is_set_null_on_therapist_delete():
    assert 'FOREIGN KEY ("ownerTherapistId") REFERENCES "Therapist"("id") ON DELETE SET NULL' in SQL
    assert 'fields: [ownerTherapistId], references: [id], onDelete: SetNull' in SCHEMA
