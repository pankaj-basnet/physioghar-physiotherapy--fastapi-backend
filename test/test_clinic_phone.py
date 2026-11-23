"""A clinic's phone may be a Nepali mobile or a landline (SCRUM-149)."""

import pytest
from fastapi import HTTPException

from app.services.phone import normalize_clinic_phone, validate_clinic_phone


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("01-4412345", "01-4412345"),
        ("014412345", "01-4412345"),
        ("01 441 2345", "01-4412345"),
        ("+977-1-4412345", "01-4412345"),
        ("00977 14412345", "01-4412345"),
        ("061-520000", "061-520000"),
        ("+977 61 520000", "061-520000"),
        ("9841234567", "9841234567"),
        ("+977 984-1234567", "9841234567"),
    ],
)
def test_valid_numbers_are_normalised(raw, expected):
    assert normalize_clinic_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "01-44123",  # too short
        "01-441234567",  # too long
        "0141234567890",
        "abc",
        "98412345",  # short mobile
        "9541234567",  # not a Nepali mobile prefix
        "+91 98765 43210",  # another country
        "12-4412345",  # no leading zero
        "01-4412345+1",
        "+977+14412345",
    ],
)
def test_junk_is_refused(raw):
    assert normalize_clinic_phone(raw) is None


def test_validate_returns_the_normalised_value():
    assert validate_clinic_phone("01 4412345") == "01-4412345"


def test_validate_answers_422_with_the_landline_message():
    with pytest.raises(HTTPException) as exc:
        validate_clinic_phone("nope")
    assert exc.value.status_code == 422
    assert exc.value.detail == "Enter a valid mobile or landline number"
