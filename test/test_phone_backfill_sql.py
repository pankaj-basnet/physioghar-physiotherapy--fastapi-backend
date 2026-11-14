"""The identity migration's backfill must agree with the runtime normaliser.

The SQL is not executed here (no database). Its three patterns are read out of
the migration file and applied with `re`, which reads them the same way
Postgres does: they use only anchors, groups, classes and `{n}`. `[:space:]`
is emulated as ASCII whitespace.

Contract: a row is either left NULL or converted to exactly the national number
the normaliser produces. The SQL may skip what the normaliser accepts; it must
never convert what the normaliser rejects, nor to a different number.
"""

import itertools
import re
from pathlib import Path

import pytest

from app.services.phone import normalize_nepal_mobile

SQL = (
    Path(__file__).resolve().parent.parent
    / "prisma"
    / "migrations"
    / "20261107090000_phone_identity"
    / "migration.sql"
).read_text(encoding="utf-8")


def _quoted(pattern: str) -> str:
    match = re.search(pattern, SQL)
    assert match, f"pattern not found in the migration: {pattern}"
    return match.group(1)


SEPARATORS = re.compile(_quoted(r"regexp_replace\(\"phone\", '([^']+)', '', 'g'\)").replace("[:space:]", r"\s"), re.ASCII)
ELIGIBLE = re.compile(_quoted(r"~ '([^']+)'"))
NATIONAL = re.compile(_quoted(r"'([^']+)',\s*'\\2'"))


def backfilled_national(raw: str) -> str | None:
    cleaned = SEPARATORS.sub("", raw)
    if not ELIGIBLE.search(cleaned):
        return None
    return NATIONAL.sub(r"\2", cleaned)


def expected_national(raw: str) -> str | None:
    normalized = normalize_nepal_mobile(raw)
    return normalized.national if normalized else None


CONVERTED = [
    "9841234567",
    "+977 9841234567",
    "977-9841234567",
    "00977 9841234567",
    "09841234567",
    "(984) 123-4567",
    "+977 0 9841234567",
    "+977-09841234567",
    "+977 (0)9841234567",
    "977 09841234567",
    "9779841234",
]
LEFT_NULL = [
    "+9841234567",
    "98+41234567",
    "98+412 34567",
    "9841234567+",
    "984123456",
    "98412345678",
    "+9779841234",
    "+919841234567",
    "01-4123456",
    "9541234567",
    "9841234567 ext 1",
    "tel:9841234567",
    "",
]


@pytest.mark.parametrize("raw", CONVERTED)
def test_these_numbers_are_converted_to_what_the_normaliser_gives(raw):
    assert expected_national(raw) is not None
    assert backfilled_national(raw) == expected_national(raw)


@pytest.mark.parametrize("raw", LEFT_NULL)
def test_these_numbers_are_left_null(raw):
    assert backfilled_national(raw) is None


PREFIXES = ["", "+977", "977", "00977", "+", "0", "+0", "00", "0977", "+9770", "9770", "+977 0", "977-0", "(977) ", "++977", "+977+"]
BASES = ["9841234567", "9612345678", "9712345678", "9512345678", "9779841234", "984123456", "98412345678"]
SUFFIXES = ["", "+", " ", "x"]
SEPARATOR_STYLES = ["", " ", "-", ".", "()"]


def _corpus():
    for prefix, base, suffix, sep in itertools.product(PREFIXES, BASES, SUFFIXES, SEPARATOR_STYLES):
        yield prefix + base[:2] + sep + base[2:6] + sep + base[6:] + suffix


def test_the_backfill_never_converts_what_the_normaliser_rejects_or_converts_differently():
    disagreements = [
        (raw, expected_national(raw), backfilled_national(raw))
        for raw in _corpus()
        if backfilled_national(raw) not in (None, expected_national(raw))
    ]

    assert disagreements == []
